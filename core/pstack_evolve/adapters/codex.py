"""OpenAI Codex CLI adapter: CODEX_HOME resolution, rollout scanner, AGENTS.md pointer, and systemd/cron schedule."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from ..pointer import (
    CODEX_AUTO_MAX_BYTES,
    DEFAULT_CODEX_MAX_THREADS,
    POINTER_MAX_BYTES,
    atomic_write_text,
    reject_symlink_chain,
    upsert_marked_codex_auto,
    upsert_marked_pointer,
    validate_codex_max_threads,
)
from ..redact import redact_secrets
from ._common import (
    DENIAL_RE,
    DENIAL_STATUSES,
    ERROR_STATUSES,
    NONZERO_EXIT_RE,
    READ_FILE_BODY_RE,
    READ_ONLY_TOOLS,
    TIMESTAMP_PREAMBLE_RE,
    NormalizedSession,
    PointerResult,
    ScanBatch,
    ScheduleResult,
    classify_workspace_path,
    command_digest,
    command_summary,
    extract_text,
    is_audit_command,
    open_contained_binary,
    parse_args_dict,
    parse_rfc3339,
    project_slug_for_path,
    resolve_home,
    validate_cron_expr,
)

COMMAND_EXEC_TOOLS = frozenset(
    {"exec", "exec_command", "shell", "shell_command", "bash", "run_command", "local_shell"}
)
CODEX_ACCOUNT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$", re.ASCII)
_SELF_DREAM_RE = re.compile(r"\bPSTACK_EVOLVE_DREAM_RUN\s*=\s*1\b")
_ROLLOUT_NAME_RE = re.compile(r"^rollout-.*\.jsonl$")
_YEAR_RE = re.compile(r"^\d{4}$")
_TWO_DIGIT_RE = re.compile(r"^\d{2}$")

DEFAULT_MAX_FILES = 200
DEFAULT_TAIL_BYTES = 2_000_000
DEFAULT_CRON = "0 23 * * *"
SERVICE_UNIT_NAME = "pstack-evolve-dream.service"
TIMER_UNIT_NAME = "pstack-evolve-dream.timer"

_USER_BOILERPLATE_PREFIXES = (
    "<environment_context>",
    "<permissions instructions>",
    "<skills_instructions>",
    "<INSTRUCTIONS>",
    "<turn_aborted>",
    "# AGENTS.md instructions",
)
_TOML_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_TOML_AGENTS_MAX_THREADS_RE = re.compile(
    r"^(\s*max_concurrent_threads_per_session\s*=\s*)([^#\r\n]*)(.*)$"
)
_DOW_MAP = {
    "0": "Sun",
    "7": "Sun",
    "sun": "Sun",
    "1": "Mon",
    "mon": "Mon",
    "2": "Tue",
    "tue": "Tue",
    "3": "Wed",
    "wed": "Wed",
    "4": "Thu",
    "thu": "Thu",
    "5": "Fri",
    "fri": "Fri",
    "6": "Sat",
    "sat": "Sat",
}


def _is_valid_codex_dir(path: Path, *, require_auth: bool) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    if require_auth:
        auth = path / "auth.json"
        return auth.is_file() and not auth.is_symlink()
    return True


def _find_codex_account_cli(
    *,
    codex_account_bin: Path | None,
    active_env: Mapping[str, str],
    home_dir: Path,
) -> Path | None:
    if codex_account_bin is not None:
        p = Path(codex_account_bin).expanduser()
        return p.resolve() if p.is_file() else None
    found = shutil.which("codex-account", path=active_env.get("PATH", ""))
    if found:
        return Path(found).resolve()
    fb = home_dir / ".local" / "bin" / "codex-account"
    return fb.resolve() if fb.is_file() else None


def resolve_codex_home(
    *,
    explicit_dir: Path | None = None,
    codex_account: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    codex_account_bin: Path | None = None,
    require_auth: bool = False,
) -> tuple[Path | None, str]:
    """Resolve Codex home read-only: --codex-dir > --codex-account > $CODEX_HOME > codex-account path > ~/.codex."""
    active_env = os.environ if env is None else env
    home_dir = resolve_home(home, active_env)

    if codex_account is not None and not CODEX_ACCOUNT_NAME_RE.fullmatch(codex_account):
        raise ValueError(f"Invalid --codex-account profile name: {codex_account!r}")

    if explicit_dir is not None:
        p = Path(explicit_dir).expanduser()
        if p.is_symlink() or not p.is_dir():
            raise ValueError(f"Invalid or symlinked --codex-dir: {explicit_dir}")
        return p.resolve(), f"explicit:{p.name}"

    if codex_account is not None:
        cli = _find_codex_account_cli(
            codex_account_bin=codex_account_bin,
            active_env=active_env,
            home_dir=home_dir,
        )
        if cli is None:
            raise FileNotFoundError(
                f"codex-account CLI not found while resolving --codex-account {codex_account!r}"
            )
        proc = subprocess.run(
            [str(cli), "path", codex_account],
            env=dict(active_env, HOME=str(home_dir)),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"codex-account path {codex_account!r} failed: {(proc.stderr or proc.stdout).strip()}"
            )
        raw_out = proc.stdout.strip()
        if not raw_out:
            raise ValueError(f"codex-account returned invalid profile dir: {raw_out!r}")
        p = Path(raw_out)
        if p.is_symlink() or not p.is_dir():
            raise ValueError(f"codex-account returned invalid profile dir: {p}")
        return p.resolve(), f"codex-account:{codex_account}"

    codex_home_raw = active_env.get("CODEX_HOME", "").strip()
    if codex_home_raw:
        p = Path(codex_home_raw).expanduser()
        if _is_valid_codex_dir(p, require_auth=require_auth):
            return p.resolve(), "env:CODEX_HOME"

    cli = _find_codex_account_cli(
        codex_account_bin=codex_account_bin,
        active_env=active_env,
        home_dir=home_dir,
    )
    if cli is not None:
        proc = subprocess.run(
            [str(cli), "path"],
            env=dict(active_env, HOME=str(home_dir)),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            p = Path(proc.stdout.strip())
            if _is_valid_codex_dir(p, require_auth=require_auth):
                return p.resolve(), f"codex-account:{p.name}"

    default_dir = home_dir / ".codex"
    if _is_valid_codex_dir(default_dir, require_auth=require_auth):
        return default_dir.resolve(), "default-dot-codex"
    return None, "none"


def _find_real_codex_bin(
    codex_bin: str,
    active_env: Mapping[str, str],
) -> str:
    if "/" in codex_bin:
        return codex_bin
    path_env = active_env.get("PATH", "")
    for directory in path_env.split(os.pathsep) if path_env else []:
        if not directory:
            continue
        found = shutil.which(codex_bin, path=directory)
        if not found:
            continue
        try:
            resolved = Path(found).resolve()
        except OSError:
            continue
        if resolved.is_file() and (codex_bin != "codex" or resolved.name != "codex-account"):
            return str(resolved)
    return f"/usr/bin/env {codex_bin}"


def _systemd_quote(arg: str) -> str:
    escaped = arg.replace("%", "%%").replace("$", "$$")
    if any(ch.isspace() or ch in ('"', "\\", "'", "$") for ch in arg):
        inner = escaped.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{inner}"'
    return escaped


def _cron_to_systemd_calendar(cron: str) -> tuple[str, str | None]:
    minute, hour, dom, month, dow = validate_cron_expr(cron)
    if dom == "*" and month == "*":
        if dow == "*":
            if minute.isdigit() and hour.isdigit():
                m, h = int(minute), int(hour)
                if 0 <= m <= 59 and 0 <= h <= 23:
                    return f"*-*-* {h:02d}:{m:02d}:00", None
            if minute == "0" and hour.startswith("*/") and hour[2:].isdigit():
                step = int(hour[2:])
                if 1 <= step <= 23:
                    return f"*-*-* 0/{step}:00:00", None
            if minute.startswith("*/") and minute[2:].isdigit() and hour == "*":
                step = int(minute[2:])
                if 1 <= step <= 59:
                    return f"*-*-* *:0/{step}:00", None
            if minute.isdigit() and hour == "*":
                m = int(minute)
                if 0 <= m <= 59:
                    return f"*-*-* *:{m:02d}:00", None
        elif dow.lower() in _DOW_MAP and minute.isdigit() and hour.isdigit():
            m, h = int(minute), int(hour)
            if 0 <= m <= 59 and 0 <= h <= 23:
                return f"{_DOW_MAP[dow.lower()]} *-*-* {h:02d}:{m:02d}:00", None
    return (
        "*-*-* 23:00:00",
        f"Complex cron expression {cron!r} could not be mapped directly to systemd OnCalendar; fell back to *-*-* 23:00:00.",
    )


def _has_self_dream_marker(obj: dict[str, Any]) -> bool:
    for holder in (obj, obj.get("payload")):
        if not isinstance(holder, dict):
            continue
        if holder.get("PSTACK_EVOLVE_DREAM_RUN") in ("1", 1, True):
            return True
        for key in ("env", "environment", "metadata"):
            sub = holder.get(key)
            if isinstance(sub, dict) and sub.get("PSTACK_EVOLVE_DREAM_RUN") in ("1", 1, True):
                return True
        if holder.get("source") == "pstack-evolve-dream" or holder.get("originator") == "pstack-evolve-dream":
            return True

    top_type = obj.get("type")
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    if top_type in ("session_meta", "turn_context"):
        return bool(_SELF_DREAM_RE.search(json.dumps(obj, ensure_ascii=False)))
    if top_type == "event_msg" and payload.get("type") == "user_message":
        text = extract_text(payload.get("message") or payload.get("text") or payload.get("content"))
        return bool(_SELF_DREAM_RE.search(text))
    if top_type == "response_item" and payload.get("type") == "message" and payload.get("role") in ("user", "developer"):
        text = extract_text(payload.get("content"))
        return bool(_SELF_DREAM_RE.search(text))
    return False


def _extract_user_texts(content: Any) -> list[str]:
    items: list[str] = []
    if isinstance(content, str):
        items.append(content)
    elif isinstance(content, list):
        for chunk in content:
            t = extract_text(chunk)
            if t:
                items.append(t)
    else:
        t = extract_text(content)
        if t:
            items.append(t)

    out: list[str] = []
    for raw in items:
        stripped = raw.strip()
        if not stripped:
            continue
        if any(stripped.startswith(prefix) for prefix in _USER_BOILERPLATE_PREFIXES):
            continue
        out.append(redact_secrets(stripped))
    return out


def _parse_tool_output_payload(raw_output: Any) -> tuple[str, int | None]:
    if isinstance(raw_output, str) and raw_output.lstrip().startswith("{"):
        try:
            obj = json.loads(raw_output)
            if isinstance(obj, dict):
                meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
                exit_code = meta.get("exit_code")
                if not isinstance(exit_code, int) or isinstance(exit_code, bool):
                    exit_code = None
                return extract_text(obj.get("output") if "output" in obj else obj), exit_code
        except json.JSONDecodeError:
            pass
    return extract_text(raw_output), None


def _read_rollout_lines(
    fh: Any,
    tail_bytes: int,
) -> tuple[list[str], list[str], bool]:
    """Read rollout lines bounded by tail_bytes while preserving initial session_meta header."""
    fsize = os.fstat(fh.fileno()).st_size
    if fsize <= tail_bytes:
        raw = fh.read(tail_bytes)
        return [], raw.decode("utf-8", errors="replace").splitlines(), False

    header_lines: list[str] = []
    bytes_read = 0
    header_cap = min(131072, fsize)
    while bytes_read < header_cap and len(header_lines) < 5:
        raw_line = fh.readline(header_cap - bytes_read)
        if not raw_line:
            break
        bytes_read += len(raw_line)
        line_str = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        header_lines.append(line_str)
        try:
            obj = json.loads(line_str)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and obj.get("type") == "session_meta":
            break
    header_end = fh.tell()

    target_pos = fsize - tail_bytes
    if target_pos > header_end:
        fh.seek(target_pos)
        tail_raw = fh.read(fsize - target_pos)
        first_nl = tail_raw.find(b"\n")
        tail_raw = tail_raw[first_nl + 1 :] if first_nl != -1 else b""
    else:
        tail_raw = fh.read(fsize - header_end)

    tail_lines = tail_raw.decode("utf-8", errors="replace").splitlines()
    return header_lines, tail_lines, True


def _discover_codex_rollouts(
    sessions_root: Path,
    cutoff: datetime | None,
    max_files: int,
) -> tuple[list[tuple[str, str, str, str]], bool, list[str]]:
    warnings: list[str] = []
    if not sessions_root.exists():
        return [], False, warnings
    if sessions_root.is_symlink() or not sessions_root.is_dir():
        warnings.append(f"Refusing symlinked or non-directory Codex sessions root: {sessions_root}")
        return [], True, warnings

    cutoff_date = (cutoff.date() - timedelta(days=7)) if cutoff is not None else None
    candidates: list[tuple[str, str, str, str]] = []

    for year_entry in sorted(sessions_root.iterdir(), key=lambda p: p.name, reverse=True):
        if not _YEAR_RE.match(year_entry.name) or year_entry.is_symlink() or not year_entry.is_dir():
            continue
        for month_entry in sorted(year_entry.iterdir(), key=lambda p: p.name, reverse=True):
            if not _TWO_DIGIT_RE.match(month_entry.name) or month_entry.is_symlink() or not month_entry.is_dir():
                continue
            for day_entry in sorted(month_entry.iterdir(), key=lambda p: p.name, reverse=True):
                if not _TWO_DIGIT_RE.match(day_entry.name) or day_entry.is_symlink() or not day_entry.is_dir():
                    continue
                if cutoff_date is not None:
                    try:
                        bucket_date = datetime(
                            int(year_entry.name), int(month_entry.name), int(day_entry.name), tzinfo=timezone.utc
                        ).date()
                        if bucket_date < cutoff_date:
                            continue
                    except ValueError:
                        continue
                for fentry in sorted(day_entry.iterdir(), key=lambda p: p.name, reverse=True):
                    if _ROLLOUT_NAME_RE.match(fentry.name):
                        candidates.append(
                            (year_entry.name, month_entry.name, day_entry.name, fentry.name)
                        )

    capped = False
    if len(candidates) > max_files:
        capped = True
        warnings.append(
            f"Codex rollout scan capped at max_files={max_files} ({len(candidates)} files found)."
        )
        candidates = candidates[:max_files]
    return candidates, capped, warnings


def _parse_codex_rollout(
    *,
    sessions_root: Path,
    rel_parts: tuple[str, ...],
    projects_root: Path,
    memory_dir: Path,
    cutoff: datetime | None,
    tail_bytes: int,
) -> tuple[NormalizedSession | None, str | None]:
    fh, err = open_contained_binary(sessions_root, rel_parts)
    if err is not None or fh is None:
        return None, err

    try:
        with fh:
            header_lines, tail_lines, truncated = _read_rollout_lines(fh, tail_bytes)
    except OSError:
        return None, "unreadable"

    session_id = Path(rel_parts[-1]).stem
    cwd = ""
    started_at = ""
    last_timestamp = ""
    is_self_dream = False
    malformed_lines = 0
    user_messages: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    calls_by_id: dict[str, dict[str, Any]] = {}
    aborted_turns = 0
    audit_invocations = 0
    tool_errors = 0
    permission_denials = 0

    def _inspect_meta_line(raw_line: str) -> None:
        nonlocal session_id, cwd, started_at, last_timestamp, is_self_dream
        stripped = raw_line.strip()
        if not stripped:
            return
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            return
        if not isinstance(obj, dict):
            return
        if _has_self_dream_marker(obj):
            is_self_dream = True
        ts = obj.get("timestamp")
        if isinstance(ts, str) and ts.strip():
            last_timestamp = ts.strip()
        t = obj.get("type")
        p = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        if t == "session_meta":
            sid = p.get("id") or p.get("session_id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
            if isinstance(p.get("cwd"), str) and p["cwd"].strip():
                cwd = p["cwd"].strip()
            pts = p.get("timestamp") or obj.get("timestamp")
            if isinstance(pts, str) and pts.strip() and not started_at:
                started_at = pts.strip()
        elif t == "turn_context" and not cwd:
            if isinstance(p.get("cwd"), str) and p["cwd"].strip():
                cwd = p["cwd"].strip()

    for line in header_lines:
        _inspect_meta_line(line)

    for raw_line in tail_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            malformed_lines += 1
            continue
        if not isinstance(obj, dict):
            malformed_lines += 1
            continue

        if _has_self_dream_marker(obj):
            is_self_dream = True
            return None, "self_dream"

        ts = obj.get("timestamp")
        if isinstance(ts, str) and ts.strip():
            last_timestamp = ts.strip()
            if not started_at:
                started_at = last_timestamp

        top_type = obj.get("type")
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else None

        if top_type == "session_meta" and payload is not None:
            sid = payload.get("id") or payload.get("session_id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
            if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                cwd = payload["cwd"].strip()
            pts = payload.get("timestamp")
            if isinstance(pts, str) and pts.strip():
                started_at = pts.strip()
            continue

        if top_type == "turn_context" and payload is not None:
            if not cwd and isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                cwd = payload["cwd"].strip()
            continue

        # Normalize either wrapped (response_item/event_msg) or top-level event shape.
        item_type = payload.get("type") if payload is not None else top_type
        item = payload if payload is not None else obj

        if top_type == "event_msg" and item_type == "turn_aborted" or top_type == "turn_aborted":
            aborted_turns += 1
            continue

        if (top_type == "event_msg" and item_type == "user_message") or item_type == "user_message":
            raw_msg = item.get("message") or item.get("text") or item.get("content")
            user_messages.extend(_extract_user_texts(raw_msg))
            continue

        if item_type == "message" and item.get("role") == "user":
            user_messages.extend(_extract_user_texts(item.get("content")))
            continue

        if item_type in ("function_call", "custom_tool_call"):
            name = str(item.get("name") or "tool")
            call_id = str(item.get("call_id") or "")
            raw_args = item.get("arguments") if "arguments" in item else item.get("input")
            args_dict = parse_args_dict(raw_args)
            is_cmd_tool = name.lower() in COMMAND_EXEC_TOOLS
            if is_cmd_tool and not args_dict and isinstance(raw_args, str) and raw_args.strip():
                args_dict = {"command": raw_args.strip()}
            cmd_str = command_summary(args_dict) if is_cmd_tool else ""
            is_audit = is_cmd_tool and is_audit_command(cmd_str)
            if is_audit:
                audit_invocations += 1
            status = str(item.get("status") or "").upper()
            entry: dict[str, Any] = {
                "name": name,
                "command": redact_secrets(cmd_str),
                "digest": command_digest(args_dict),
                "status": status or "OK",
                "is_error": False,
                "is_denial": False,
                "is_audit": is_audit,
            }
            tool_calls.append(entry)
            if call_id:
                calls_by_id[call_id] = entry
            continue

        if item_type in ("function_call_output", "custom_tool_call_output"):
            call_id = str(item.get("call_id") or "")
            out_text, parsed_exit = _parse_tool_output_payload(item.get("output"))
            raw_exit = item.get("exit_code")
            exit_code = (
                raw_exit
                if isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
                else parsed_exit
            )
            status = str(item.get("status") or "").upper()
            entry = calls_by_id.get(call_id)
            if entry is None:
                entry = {
                    "name": "tool",
                    "command": "",
                    "digest": "",
                    "status": "OK",
                    "is_error": False,
                    "is_denial": False,
                    "is_audit": False,
                }
                tool_calls.append(entry)

            body_no_preamble = TIMESTAMP_PREAMBLE_RE.sub("", out_text.lstrip())
            if entry["name"] in READ_ONLY_TOOLS and READ_FILE_BODY_RE.match(body_no_preamble):
                continue

            is_denial = status in DENIAL_STATUSES or bool(DENIAL_RE.search(body_no_preamble))
            is_error = (
                status in ERROR_STATUSES
                or (exit_code is not None and exit_code != 0)
                or body_no_preamble.lstrip().startswith("Script failed")
                or bool(NONZERO_EXIT_RE.search(body_no_preamble))
            )
            if is_denial and not entry["is_denial"]:
                entry["status"] = "DENIED"
                entry["is_denial"] = True
                permission_denials += 1
            elif is_error and not entry["is_error"]:
                entry["status"] = "ERROR"
                entry["is_error"] = True
                tool_errors += 1
            continue

    if is_self_dream:
        return None, "self_dream"

    for entry in tool_calls:
        if entry["is_denial"] or entry["is_error"]:
            continue
        st = str(entry.get("status") or "").upper()
        if st in DENIAL_STATUSES:
            entry["status"] = "DENIED"
            entry["is_denial"] = True
            permission_denials += 1
        elif st in ERROR_STATUSES:
            entry["status"] = "ERROR"
            entry["is_error"] = True
            tool_errors += 1

    if not cwd:
        return None, "missing_cwd"

    cwd_path = Path(os.path.abspath(cwd))
    eligible, reason = classify_workspace_path(cwd_path, projects_root, memory_dir)
    if not eligible:
        return None, f"excluded:{reason}"

    if cutoff is not None:
        ts_check = parse_rfc3339(last_timestamp) or parse_rfc3339(started_at)
        if ts_check is not None and ts_check < cutoff:
            return None, "before_cutoff"

    slug = project_slug_for_path(cwd_path, projects_root)
    return (
        NormalizedSession(
            harness="codex",
            session_id=session_id,
            project_slug=slug,
            cwd=str(cwd_path),
            started_at=started_at,
            user_messages=user_messages,
            tool_calls=tool_calls,
            aborted_turns=aborted_turns,
            audit_invocations=audit_invocations,
            tool_errors=tool_errors,
            permission_denials=permission_denials,
            malformed_lines=malformed_lines,
            truncated=truncated,
        ),
        None,
    )


def _validate_toml_agents_max_threads(content: str, expected: int) -> None:
    """Validate rendered TOML parses cleanly and sets agents.max_concurrent_threads_per_session."""
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        return
    try:
        parsed = tomllib.loads(content)
    except Exception as exc:
        raise ValueError(f"Refusing to write invalid Codex config.toml: {exc}") from exc
    agents = parsed.get("agents")
    if not isinstance(agents, dict) or agents.get("max_concurrent_threads_per_session") != expected:
        raise ValueError(
            "Rendered Codex config.toml did not parse expected agents.max_concurrent_threads_per_session"
        )


def upsert_codex_agents_max_threads(
    config_path: Path,
    max_threads: int = DEFAULT_CODEX_MAX_THREADS,
) -> dict[str, Any]:
    """Non-destructively upsert [agents].max_concurrent_threads_per_session in Codex config.toml."""
    cap = validate_codex_max_threads(max_threads)
    dest = reject_symlink_chain(config_path)

    existing_text: str | None = None
    existing_mode: int | None = None
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(dest, os.O_RDONLY | o_nofollow | o_nonblock)
    except FileNotFoundError:
        fd = None
    except OSError as exc:
        raise ValueError(f"Refusing unreadable or symlinked Codex config.toml: {dest}") from exc
    if fd is not None:
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Refusing non-regular Codex config.toml: {dest}")
            existing_mode = stat.S_IMODE(st.st_mode)
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            raw_bytes = b"".join(chunks)
        finally:
            os.close(fd)
        try:
            existing_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Codex config.toml is not valid UTF-8: {dest}") from exc

    eol = "\r\n" if (existing_text is not None and "\r\n" in existing_text) else "\n"
    setting_line = f"max_concurrent_threads_per_session = {cap}"

    if existing_text is None or existing_text == "":
        new_text = f"[agents]{eol}{setting_line}{eol}"
        action = "created" if existing_text is None else "updated"
    else:
        lines = existing_text.replace("\r\n", "\n").split("\n")
        had_trailing_nl = existing_text.endswith(("\n", "\r\n"))
        if had_trailing_nl and lines and lines[-1] == "":
            lines = lines[:-1]

        agents_header_idx: int | None = None
        section_end_idx = len(lines)
        for idx, line in enumerate(lines):
            m = _TOML_SECTION_RE.match(line)
            if not m:
                continue
            sec_name = m.group(1).strip()
            if agents_header_idx is None:
                if sec_name == "agents":
                    agents_header_idx = idx
            else:
                section_end_idx = idx
                break

        if agents_header_idx is None:
            out_lines = list(lines)
            if out_lines and out_lines[-1].strip() != "":
                out_lines.append("")
            out_lines.extend(["[agents]", setting_line])
            action = "appended"
        else:
            out_lines = list(lines)
            replaced = False
            for idx in range(agents_header_idx + 1, section_end_idx):
                m_key = _TOML_AGENTS_MAX_THREADS_RE.match(out_lines[idx])
                if m_key:
                    suffix = m_key.group(3)
                    out_lines[idx] = f"{m_key.group(1)}{cap}{suffix}"
                    replaced = True
                    break
            if not replaced:
                out_lines.insert(agents_header_idx + 1, setting_line)
            action = "updated"

        new_text = eol.join(out_lines) + eol
        if new_text == existing_text:
            action = "unchanged"

    _validate_toml_agents_max_threads(new_text, cap)
    changed = existing_text is None or new_text != existing_text
    if changed:
        atomic_write_text(dest, new_text, mode=existing_mode if existing_mode is not None else 0o600)

    return {
        "path": str(dest),
        "max_threads": cap,
        "action": action,
        "changed": changed,
    }


class CodexAdapter:
    """HarnessAdapter for OpenAI Codex CLI ($CODEX_HOME, AGENTS.md, rollouts, systemd/cron)."""

    name = "codex"

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
    ) -> bool:
        resolved, _ = resolve_codex_home(env=env, home=home)
        return resolved is not None

    def install_pointer(
        self,
        memory_dir: Path,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        codex_home: Path | None = None,
        codex_account: str | None = None,
        codex_account_bin: Path | None = None,
        agents_path: Path | None = None,
        **kwargs: Any,
    ) -> PointerResult:
        del kwargs
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)

        if agents_path is not None:
            target = Path(os.path.abspath(os.path.expanduser(agents_path)))
        else:
            resolved, _ = resolve_codex_home(
                explicit_dir=codex_home,
                codex_account=codex_account,
                env=active_env,
                home=home_dir,
                codex_account_bin=codex_account_bin,
            )
            if resolved is None:
                env_codex = active_env.get("CODEX_HOME", "").strip()
                resolved = (
                    Path(os.path.abspath(os.path.expanduser(env_codex)))
                    if env_codex
                    else (home_dir / ".codex")
                )
            target = resolved / "AGENTS.md"

        res = upsert_marked_pointer(target, memory_dir)
        block_bytes = int(res["block_bytes"])
        if block_bytes > POINTER_MAX_BYTES:
            raise ValueError(f"Codex pointer block exceeds {POINTER_MAX_BYTES} B")
        return PointerResult(
            harness=self.name,
            path=Path(res["path"]),
            bytes=block_bytes,
            changed=bool(res["changed"]),
        )

    def install_auto_orchestration(
        self,
        *,
        max_threads: int = DEFAULT_CODEX_MAX_THREADS,
        update_config: bool = True,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        codex_home: Path | None = None,
        codex_account: str | None = None,
        codex_account_bin: Path | None = None,
        agents_path: Path | None = None,
        config_path: Path | None = None,
    ) -> dict[str, Any]:
        """Install opt-in bounded adaptive-swarm + auto audit-cap orchestration into Codex."""
        cap = validate_codex_max_threads(max_threads)
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)

        resolved: Path | None = None
        if agents_path is None or (update_config and config_path is None):
            resolved, _ = resolve_codex_home(
                explicit_dir=codex_home,
                codex_account=codex_account,
                env=active_env,
                home=home_dir,
                codex_account_bin=codex_account_bin,
            )
            if resolved is None:
                env_codex = active_env.get("CODEX_HOME", "").strip()
                resolved = (
                    Path(os.path.abspath(os.path.expanduser(env_codex)))
                    if env_codex
                    else (home_dir / ".codex")
                )

        if agents_path is not None:
            agents_target = Path(os.path.abspath(os.path.expanduser(agents_path)))
        else:
            assert resolved is not None
            agents_target = resolved / "AGENTS.md"

        agents_res = upsert_marked_codex_auto(agents_target, max_threads=cap)
        if int(agents_res["block_bytes"]) > CODEX_AUTO_MAX_BYTES:
            raise ValueError(f"Codex auto block exceeds {CODEX_AUTO_MAX_BYTES} B")

        out: dict[str, Any] = {
            "harness": self.name,
            "agents_path": str(agents_res["path"]),
            "agents_bytes": int(agents_res["block_bytes"]),
            "agents_changed": bool(agents_res["changed"]),
            "agents_action": str(agents_res["action"]),
            "max_threads": cap,
            "config_path": None,
            "config_changed": False,
            "config_action": "skipped",
        }
        if update_config:
            if config_path is not None:
                cfg_target = Path(os.path.abspath(os.path.expanduser(config_path)))
            else:
                assert resolved is not None
                cfg_target = resolved / "config.toml"
            cfg_res = upsert_codex_agents_max_threads(cfg_target, max_threads=cap)
            out["config_path"] = str(cfg_res["path"])
            out["config_changed"] = bool(cfg_res["changed"])
            out["config_action"] = str(cfg_res["action"])
        return out

    def install_schedule(
        self,
        memory_dir: Path,
        *,
        projects_root: Path | None = None,
        cli_path: Path | None = None,
        systemd_dir: Path | None = None,
        schedule_format: str = "systemd",
        cron: str = DEFAULT_CRON,
        codex_bin: str = "codex",
        codex_home: Path | None = None,
        codex_account: str | None = None,
        codex_account_bin: Path | None = None,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        **kwargs: Any,
    ) -> ScheduleResult:
        del kwargs
        if schedule_format not in ("systemd", "cron"):
            raise ValueError(f"Unsupported schedule_format {schedule_format!r}; expected 'systemd' or 'cron'")

        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)
        mem_abs = reject_symlink_chain(memory_dir)

        if projects_root is None:
            proot_abs = (
                mem_abs.parent.parent
                if mem_abs.parent.name == ".pstack-evolve"
                else (home_dir / "Projects")
            )
        else:
            proot_abs = Path(os.path.abspath(os.path.expanduser(projects_root)))

        resolved_codex, _ = resolve_codex_home(
            explicit_dir=codex_home,
            codex_account=codex_account,
            env=active_env,
            home=home_dir,
            codex_account_bin=codex_account_bin,
        )

        cron_fields = validate_cron_expr(cron)
        cron_str = " ".join(cron_fields)

        if cli_path is not None:
            cli_abs = Path(os.path.abspath(os.path.expanduser(cli_path)))
            dream_cmd = f"python3 {shlex.quote(str(cli_abs))} dream"
        else:
            dream_cmd = "pstack-evolve dream"

        proposed_dir = mem_abs / "proposed"
        prompt = (
            f"[pstack-evolve-dream PSTACK_EVOLVE_DREAM_RUN=1] "
            f"Run `{dream_cmd} --projects-root {proot_abs} --memory-dir {mem_abs} --hours 24 --format json`, "
            f"inspect {mem_abs / 'inbox.md'}, and draft at most 3 high-signal cited proposals into "
            f"{proposed_dir}/YYYY-MM-DD.md. Never edit live memory files, skills, or rules."
        )

        warnings: list[str] = []

        if schedule_format == "cron":
            env_parts = ["PSTACK_EVOLVE_DREAM_RUN=1"]
            if resolved_codex is not None:
                env_parts.append(f"CODEX_HOME={shlex.quote(str(resolved_codex))}")
            exec_cmd = (
                f"{shlex.quote(codex_bin)} exec -C {shlex.quote(str(mem_abs))} "
                f"-s workspace-write {shlex.quote(prompt)}"
            )
            cron_line = f"{cron_str} {' '.join(env_parts)} {exec_cmd}"
            return ScheduleResult(
                harness=self.name,
                written_paths=[],
                activation_hint=cron_line,
                warnings=warnings,
            )

        target_dir = (
            Path(os.path.abspath(os.path.expanduser(systemd_dir)))
            if systemd_dir is not None
            else (home_dir / ".config" / "systemd" / "user")
        )
        service_path = target_dir / SERVICE_UNIT_NAME
        timer_path = target_dir / TIMER_UNIT_NAME

        calendar_expr, cal_warn = _cron_to_systemd_calendar(cron_str)
        if cal_warn:
            warnings.append(cal_warn)

        codex_exec_bin = _find_real_codex_bin(codex_bin, active_env)
        if codex_exec_bin.startswith("/usr/bin/env "):
            bare_name = codex_exec_bin[len("/usr/bin/env ") :]
            exec_prefix = f"/usr/bin/env {_systemd_quote(bare_name)}"
        else:
            exec_prefix = _systemd_quote(codex_exec_bin)

        exec_start = (
            f"{exec_prefix} exec -C {_systemd_quote(str(mem_abs))} "
            f"-s workspace-write {_systemd_quote(prompt)}"
        )

        env_lines = ["Environment=PSTACK_EVOLVE_DREAM_RUN=1"]
        if resolved_codex is not None:
            env_lines.append(f"Environment={_systemd_quote(f'CODEX_HOME={resolved_codex}')}")

        service_content = "\n".join(
            [
                "[Unit]",
                "Description=pstack-evolve nightly cross-harness dreaming (draft-only)",
                "",
                "[Service]",
                "Type=oneshot",
                f"WorkingDirectory={str(mem_abs).replace('%', '%%')}",
                *env_lines,
                f"ExecStart={exec_start}",
                "",
            ]
        )
        timer_content = "\n".join(
            [
                "[Unit]",
                "Description=Nightly timer for pstack-evolve dreaming",
                "",
                "[Timer]",
                f"OnCalendar={calendar_expr}",
                "Persistent=true",
                "",
                "[Install]",
                "WantedBy=timers.target",
                "",
            ]
        )

        atomic_write_text(service_path, service_content, mode=0o600)
        atomic_write_text(timer_path, timer_content, mode=0o600)

        return ScheduleResult(
            harness=self.name,
            written_paths=[service_path, timer_path],
            activation_hint=f"systemctl --user enable --now {TIMER_UNIT_NAME}",
            warnings=warnings,
        )

    def scan_sessions(
        self,
        projects_root: Path,
        memory_dir: Path,
        since_utc: datetime | None = None,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        codex_home: Path | None = None,
        codex_account: str | None = None,
        codex_account_bin: Path | None = None,
        max_files: int = DEFAULT_MAX_FILES,
        tail_bytes: int = DEFAULT_TAIL_BYTES,
        **kwargs: Any,
    ) -> ScanBatch:
        del kwargs
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)
        proot_abs = Path(os.path.abspath(os.path.expanduser(projects_root)))
        mem_abs = Path(os.path.abspath(os.path.expanduser(memory_dir)))

        resolved_codex, _ = resolve_codex_home(
            explicit_dir=codex_home,
            codex_account=codex_account,
            env=active_env,
            home=home_dir,
            codex_account_bin=codex_account_bin,
        )
        if resolved_codex is None:
            return ScanBatch(
                harness=self.name,
                sessions=[],
                partial_discovery=True,
                warnings=["Codex home directory not found; skipped Codex session scan."],
            )

        cutoff: datetime | None = None
        if since_utc is not None:
            cutoff = (
                since_utc.replace(tzinfo=timezone.utc)
                if since_utc.tzinfo is None
                else since_utc.astimezone(timezone.utc)
            )

        sessions_root = resolved_codex / "sessions"
        candidates, capped, warnings = _discover_codex_rollouts(
            sessions_root, cutoff, max_files
        )
        partial_discovery = capped
        sessions: list[NormalizedSession] = []
        seen_projects: set[str] = set()

        for rel_parts in candidates:
            sess, err = _parse_codex_rollout(
                sessions_root=sessions_root,
                rel_parts=rel_parts,
                projects_root=proot_abs,
                memory_dir=mem_abs,
                cutoff=cutoff,
                tail_bytes=tail_bytes,
            )
            if err == "symlink_blocked":
                partial_discovery = True
                warnings.append(f"Skipped symlinked Codex rollout: {'/'.join(rel_parts)}")
            elif err == "unreadable":
                partial_discovery = True
                warnings.append(f"Unreadable Codex rollout: {'/'.join(rel_parts)}")
            elif sess is not None:
                sessions.append(sess)
                seen_projects.add(sess.project_slug)

        return ScanBatch(
            harness=self.name,
            sessions=sessions,
            partial_discovery=partial_discovery,
            warnings=warnings,
            projects_scanned=len(seen_projects),
        )
