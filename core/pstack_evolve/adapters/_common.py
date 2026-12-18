"""Shared adapter protocol, normalized dataclasses, and symlink-safe transcript helpers."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

from ..pointer import reject_symlink_chain

ERROR_STATUSES = frozenset({"ERROR", "FAILED", "FAILURE", "TIMEOUT", "TIMED_OUT"})
DENIAL_STATUSES = frozenset({"DENIED", "REJECTED", "PERMISSION_DENIED", "BLOCKED", "FORBIDDEN"})
STALLED_STATUSES = ERROR_STATUSES | DENIAL_STATUSES | frozenset({"CANCELLED", "CANCELED", "ABORTED"})

NONZERO_EXIT_RE = re.compile(
    r"(?:command exited with code|process exited with code|exited with (?:status|code)|exit code:?)\s+([1-9]\d*)\b",
    re.IGNORECASE,
)
TIMESTAMP_PREAMBLE_RE = re.compile(r"^(?:(?:Created At|Completed At):\s*[^\n]*\n)+", re.IGNORECASE)
READ_FILE_BODY_RE = re.compile(r"^Showing lines \d+-\d+ of \d+", re.IGNORECASE)
READ_ONLY_TOOLS = frozenset(
    {"read_file", "view_file", "read_board", "grep_search", "find_by_name", "list_dir"}
)
DENIAL_RE = re.compile(
    r"(?:permission\s+denied|auto[-\s]?denied|access\s+denied|operation\s+not\s+permitted|"
    r"\b403\s+forbidden\b|blocked\s+by\s+(?:policy|sandbox))",
    re.IGNORECASE,
)
AUDIT_CMD_RE = re.compile(
    r"(?:"
    r"\bcodex(?:-[a-z0-9_-]+)?(?:\s+\S+){0,2}\s+exec\b"
    r"|\bagy(?:\s+(?:--?[a-z0-9_-]+(?:\s+\S+)?)){0,6}\s+(?:-p|--print)\b"
    r"|\bclaude(?:\s+(?:--?[a-z0-9_-]+(?:\s+\S+)?)){0,6}\s+-p\b"
    r")",
    re.IGNORECASE,
)
CRON_TOKEN_RE = re.compile(r"^[0-9*,/\-A-Za-z]+$")


@dataclass
class NormalizedSession:
    """Harness-normalized representation of a single coding session."""

    harness: str
    session_id: str
    project_slug: str
    cwd: str
    started_at: str
    user_messages: list[str]
    tool_calls: list[dict[str, Any]]
    aborted_turns: int
    audit_invocations: int
    tool_errors: int
    permission_denials: int = 0
    malformed_lines: int = 0
    truncated: bool = False
    status: str = ""


@dataclass
class ScanBatch:
    """Result returned by HarnessAdapter.scan_sessions."""

    harness: str
    sessions: list[NormalizedSession]
    partial_discovery: bool
    warnings: list[str]
    projects_scanned: int = 0
    excluded_projects: int = 0


@dataclass
class PointerResult:
    """Result returned by HarnessAdapter.install_pointer."""

    harness: str
    path: Path
    bytes: int
    changed: bool


@dataclass
class ScheduleResult:
    """Result returned by HarnessAdapter.install_schedule."""

    harness: str
    written_paths: list[Path]
    activation_hint: str
    warnings: list[str] = field(default_factory=list)


@runtime_checkable
class HarnessAdapter(Protocol):
    """Protocol implemented by every harness adapter."""

    name: str

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
    ) -> bool: ...

    def install_pointer(
        self,
        memory_dir: Path,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        **kwargs: Any,
    ) -> PointerResult: ...

    def install_schedule(
        self,
        memory_dir: Path,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        **kwargs: Any,
    ) -> ScheduleResult: ...

    def scan_sessions(
        self,
        projects_root: Path,
        memory_dir: Path,
        since_utc: datetime | None = None,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        **kwargs: Any,
    ) -> ScanBatch: ...


def resolve_home(home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    """Resolve user home directory from explicit path, env['HOME'], or Path.home()."""
    if home is not None:
        return Path(os.path.abspath(os.path.expanduser(home)))
    if env is not None:
        env_home = env.get("HOME", "").strip()
        if env_home:
            return Path(os.path.abspath(os.path.expanduser(env_home)))
    return Path(os.path.abspath(Path.home()))


def open_contained_binary(
    scope_root: Path,
    rel_parts: tuple[str, ...],
) -> tuple[io.BufferedReader | None, str | None]:
    """Open a regular file inside scope_root without traversing symlinks."""
    if not rel_parts or any(p in ("", ".", "..") or "/" in p or "\\" in p or "\x00" in p for p in rel_parts):
        return None, "symlink_blocked"
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)

    try:
        if stat.S_ISLNK(os.lstat(scope_root).st_mode):
            return None, "symlink_blocked"
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"

    cur = scope_root
    for part in rel_parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            return None, "unreadable"
        if stat.S_ISLNK(st.st_mode):
            return None, "symlink_blocked"

    cur_fd: int | None = None
    try:
        cur_fd = os.open(scope_root, os.O_RDONLY | o_directory | o_nofollow)
        for part in rel_parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | o_directory | o_nofollow, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = nxt
        file_fd = os.open(rel_parts[-1], os.O_RDONLY | o_nofollow | o_nonblock, dir_fd=cur_fd)
        os.close(cur_fd)
        cur_fd = None
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            os.close(file_fd)
            return None, "unreadable"
        return os.fdopen(file_fd, "rb"), None
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlink_blocked"
        return None, "unreadable"
    finally:
        if cur_fd is not None:
            try:
                os.close(cur_fd)
            except OSError:
                pass


def read_existing_text_nofollow(path: Path) -> str | None:
    """Safely read existing UTF-8 text file via O_NOFOLLOW; return None if missing."""
    dest = reject_symlink_chain(path)
    if not dest.parent.exists():
        return None
    fh, err = open_contained_binary(dest.parent, (dest.name,))
    if err == "symlink_blocked":
        raise ValueError(f"refusing symlink target: {dest}")
    if err is not None or fh is None:
        return None
    try:
        with fh:
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def classify_workspace_path(
    path: Path,
    projects_root: Path,
    memory_dir: Path,
) -> tuple[bool, str]:
    """Return (eligible, reason) for a candidate project or session cwd path."""
    p_abs = Path(os.path.abspath(str(path)))
    proot = Path(os.path.abspath(str(projects_root)))
    mdir = Path(os.path.abspath(str(memory_dir)))

    posix = p_abs.as_posix()
    proot_posix = proot.as_posix()
    proot_is_ephemeral = any(
        proot_posix == e or proot_posix.startswith(e + "/")
        for e in ("/tmp", "/var/tmp", "/dev/shm")
    )
    if not proot_is_ephemeral:
        for ephem in ("/tmp", "/var/tmp", "/dev/shm"):
            if posix == ephem or posix.startswith(ephem + "/"):
                return False, "ephemeral_path"

    if p_abs == mdir or mdir in p_abs.parents:
        return False, "memory_dir"

    if (
        "/benchmarks/results/" in posix
        or posix.endswith("/benchmarks/results")
        or "blind-judge-inbox" in posix
    ):
        return False, "benchmark_artifact"

    if p_abs == proot:
        return True, "projects_root"

    if proot not in p_abs.parents:
        if any(posix == e or posix.startswith(e + "/") for e in ("/tmp", "/var/tmp", "/dev/shm")):
            return False, "ephemeral_path"
        return False, "outside_projects_root"

    rel = p_abs.relative_to(proot)
    for part in rel.parts:
        if part.startswith("."):
            return False, f"hidden_dir:{part}"

    return True, "included"


def project_slug_for_path(path: Path, projects_root: Path, fallback: str = "") -> str:
    """Derive a stable repository slug for a contained workspace path."""
    p_abs = Path(os.path.abspath(str(path)))
    proot = Path(os.path.abspath(str(projects_root)))
    if p_abs == proot:
        return fallback or proot.name
    if proot in p_abs.parents:
        return p_abs.relative_to(proot).parts[0]
    return fallback or p_abs.name or "workspace"


def parse_rfc3339(value: Any) -> datetime | None:
    """Parse an ISO-8601/RFC-3339 timestamp string into UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_text(val: Any) -> str:
    """Recursively flatten message/output payloads into readable text."""
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            t = extract_text(item)
            if t:
                parts.append(t)
        return "\n".join(parts)
    if isinstance(val, dict):
        for k in ("text", "content", "message", "output", "stderr", "error"):
            if k in val and val[k]:
                return extract_text(val[k])
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def parse_args_dict(raw_args: Any) -> dict[str, Any]:
    """Parse JSON-encoded or dict tool arguments safely."""
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str) and raw_args.strip().startswith("{"):
        try:
            obj = json.loads(raw_args)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


def command_digest(args: Any) -> str:
    """Compute a normalized short hash of the primary command or file argument."""
    if not isinstance(args, dict):
        return ""
    for k in ("CommandLine", "command", "cmd", "input", "Path", "path", "TargetFile", "file"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            norm = " ".join(v.strip().split())
            return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    return ""


def command_summary(args: Any) -> str:
    """Extract primary command or target string from tool arguments."""
    if not isinstance(args, dict):
        return ""
    for k in ("CommandLine", "command", "cmd", "input", "Path", "path", "TargetFile", "file"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            return " ".join(v.strip().split())
    return ""


def is_audit_command(cmd: str) -> bool:
    """Return True if a command invokes a cross-vendor CLI auditor."""
    return bool(cmd and AUDIT_CMD_RE.search(cmd))


def validate_cron_expr(cron: str) -> list[str]:
    """Validate strict 5-field cron expression and return its fields."""
    fields = cron.strip().split()
    if len(fields) != 5 or not all(CRON_TOKEN_RE.match(f) for f in fields):
        raise ValueError(f"expected strict 5-field cron expression, got: {cron!r}")
    return fields
