"""Harness-agnostic friction signal extraction, inbox reader, and (date, harness)-deduped telemetry."""

from __future__ import annotations

import errno
import hashlib
import inspect
import json
import os
import re
import stat
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .adapters import HarnessAdapter, NormalizedSession, ScanBatch, get_adapters
from .adapters._common import (
    DENIAL_STATUSES,
    ERROR_STATUSES,
    STALLED_STATUSES,
    is_audit_command,
    open_contained_binary,
    read_existing_text_nofollow,
    resolve_home,
)
from .pointer import atomic_write_text, ensure_dir_nofollow, reject_symlink_chain
from .redact import redact_secrets

MAX_INBOX_BYTES = 256 * 1024
MAX_SNIPPETS_PER_SESSION = 3
MAX_SNIPPET_CHARS = 240
DEFAULT_RETRY_THRESHOLD = 2
AUDIT_SPIKE_THRESHOLD = 4
DEFAULT_ROUTINE_ID = "pstack-evolve-dream"

USER_CORRECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("no,", re.compile(r"(?:^|[\s(])no\s*,|^\s*no[.!](?:\s|$)", re.IGNORECASE)),
    ("nope", re.compile(r"\bnope\b", re.IGNORECASE)),
    ("instead", re.compile(r"\binstead\b", re.IGNORECASE)),
    ("don't", re.compile(r"\b(?:don't|dont|do not)\b", re.IGNORECASE)),
    ("stop", re.compile(r"\bstop\b", re.IGNORECASE)),
    ("wrong", re.compile(r"\bwrong\b", re.IGNORECASE)),
    ("actually", re.compile(r"\bactually\b", re.IGNORECASE)),
    ("revert", re.compile(r"\b(?:revert|undo)\b", re.IGNORECASE)),
    ("not what I asked", re.compile(r"\bnot what i\b", re.IGNORECASE)),
    ("still broken", re.compile(r"\bstill broken\b", re.IGNORECASE)),
    ("why did you", re.compile(r"\bwhy did you\b", re.IGNORECASE)),
)

_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_utc(dt: datetime | None = None) -> datetime:
    """Return a timezone-aware UTC datetime, defaulting to current UTC time."""
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def append_jsonl_nofollow(path: Path, row: Mapping[str, Any]) -> None:
    """Append one JSON object line with 0700 parent dirs, 0600 file perms, and O_NOFOLLOW checks."""
    dest = reject_symlink_chain(path)
    if not dest.name:
        raise ValueError(f"invalid JSONL destination path: {path}")
    ensure_dir_nofollow(dest.parent, mode=0o700)
    dest = reject_symlink_chain(dest)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    try:
        parent_fd = os.open(dest.parent, os.O_RDONLY | o_directory | o_nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symlink parent directory: {dest.parent}") from exc
        raise
    fd: int | None = None
    try:
        try:
            fd = os.open(
                dest.name,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | o_nofollow,
                0o600,
                dir_fd=parent_fd,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"refusing symlink target: {dest}") from exc
            raise
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing non-regular file target: {dest}")
        os.fchmod(fd, 0o600)
        payload = (json.dumps(dict(row), sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(f"short write appending JSONL line to {dest}")
            written += n
        os.fsync(fd)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent_fd)


def _command_digest_str(cmd: str) -> str:
    norm = " ".join(cmd.strip().split())
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def extract_session_signals(
    session: NormalizedSession,
    *,
    retry_threshold: int = DEFAULT_RETRY_THRESHOLD,
    audit_spike_threshold: int = AUDIT_SPIKE_THRESHOLD,
) -> dict[str, Any]:
    """Extract redacted correction snippets, retry loops, errors, denials, stalls, and audit spikes."""
    if retry_threshold < 1:
        raise ValueError("retry_threshold must be >= 1")
    if audit_spike_threshold < 1:
        raise ValueError("audit_spike_threshold must be >= 1")

    corrections = 0
    snippets: list[dict[str, Any]] = []
    for idx, raw_msg in enumerate(session.user_messages, start=1):
        text = str(raw_msg or "").strip()
        if not text:
            continue
        matched_labels = [lbl for lbl, pat in USER_CORRECTION_PATTERNS if pat.search(text)]
        if matched_labels:
            corrections += 1
            if len(snippets) < MAX_SNIPPETS_PER_SESSION:
                one_line = " ".join(redact_secrets(text).split())
                if len(one_line) > MAX_SNIPPET_CHARS:
                    one_line = one_line[: MAX_SNIPPET_CHARS - 3].rstrip() + "..."
                snippets.append(
                    {
                        "index": idx,
                        "markers": matched_labels[:3],
                        "text": one_line,
                    }
                )

    fail_counts: Counter[tuple[str, str]] = Counter()
    tc_errors = 0
    tc_denials = 0
    tc_audits = 0

    for tc in session.tool_calls:
        if not isinstance(tc, dict):
            continue
        tool_name = str(tc.get("name") or tc.get("tool") or "tool")
        status = str(tc.get("status") or "").upper()
        cmd = str(tc.get("command") or "")
        digest = str(tc.get("digest") or "") or _command_digest_str(cmd)

        is_denial = bool(tc.get("is_denial")) or status in DENIAL_STATUSES
        is_error = (not is_denial) and (bool(tc.get("is_error")) or status in ERROR_STATUSES)
        is_audit = bool(tc.get("is_audit")) or (bool(cmd) and is_audit_command(cmd))

        if is_audit:
            tc_audits += 1
        if is_denial:
            tc_denials += 1
        elif is_error:
            tc_errors += 1
            if digest:
                fail_counts[(tool_name, digest)] += 1

    retry_loops = sum(1 for cnt in fail_counts.values() if cnt >= retry_threshold)
    tool_errors = max(int(session.tool_errors or 0), tc_errors)
    permission_denials = max(int(session.permission_denials or 0), tc_denials)
    audit_rounds = max(int(session.audit_invocations or 0), tc_audits)
    audit_spike = audit_rounds >= audit_spike_threshold

    aborted = max(0, int(session.aborted_turns or 0))
    stalls = (
        aborted
        if aborted > 0
        else (1 if str(session.status or "").strip().upper() in STALLED_STATUSES else 0)
    )

    return {
        "harness": session.harness,
        "session_id": session.session_id,
        "project_slug": session.project_slug,
        "cwd": redact_secrets(str(session.cwd or "")),
        "started_at": session.started_at,
        "corrections": corrections,
        "retry_loops": retry_loops,
        "tool_errors": tool_errors,
        "permission_denials": permission_denials,
        "stalls": stalls,
        "audit_rounds": audit_rounds,
        "audit_spike": audit_spike,
        "malformed_lines": int(session.malformed_lines or 0),
        "truncated": bool(session.truncated),
        "snippets": snippets,
    }


def read_inbox_items(memory_dir: Path) -> list[str]:
    """Read non-empty, non-comment bullets from <memory-dir>/inbox.md with secret redaction."""
    mem_abs = reject_symlink_chain(memory_dir)
    if not mem_abs.exists():
        return []
    fh, err = open_contained_binary(mem_abs, ("inbox.md",))
    if err == "symlink_blocked":
        raise ValueError(f"refusing symlinked inbox file: {mem_abs / 'inbox.md'}")
    if err is not None or fh is None:
        return []
    try:
        with fh:
            raw = fh.read(MAX_INBOX_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return []

    raw_no_comments = _HTML_COMMENT_RE.sub("", raw)
    items: list[str] = []
    for line in raw_no_comments.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("<!--") or s.startswith("Drop quick notes"):
            continue
        cleaned = redact_secrets(s.lstrip("-* ").strip())
        if cleaned:
            items.append(cleaned[:MAX_SNIPPET_CHARS])
    return items


def upsert_daily_telemetry(
    telemetry_path: Path,
    rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Atomically upsert daily_telemetry.jsonl rows keyed by (date, harness)."""
    dest = reject_symlink_chain(telemetry_path)
    ensure_dir_nofollow(dest.parent, mode=0o700)

    merged: dict[tuple[str, str], dict[str, Any]] = {}
    existing_raw = read_existing_text_nofollow(dest)
    if existing_raw is not None:
        for line in existing_raw.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            date_val = str(obj.get("date") or obj.get("ts") or "")[:10]
            if not _DATE_RE.fullmatch(date_val):
                continue
            harness_val = str(obj.get("harness") or "shared").strip().lower() or "shared"
            normalized = dict(obj)
            normalized["date"] = date_val
            normalized["harness"] = harness_val
            merged[(date_val, harness_val)] = normalized

    upserted: list[dict[str, Any]] = []
    for row in rows:
        date_val = str(row.get("date") or "")[:10]
        harness_val = str(row.get("harness") or "").strip().lower()
        if not _DATE_RE.fullmatch(date_val) or not harness_val:
            raise ValueError(f"telemetry row requires YYYY-MM-DD 'date' and non-empty 'harness': {row!r}")
        clean_row = dict(row)
        clean_row["date"] = date_val
        clean_row["harness"] = harness_val
        merged[(date_val, harness_val)] = clean_row
        upserted.append(clean_row)

    ordered_keys = sorted(merged.keys())
    serialized = "".join(
        json.dumps(merged[k], sort_keys=True, ensure_ascii=False) + "\n" for k in ordered_keys
    )
    atomic_write_text(dest, serialized, mode=0o600)
    return upserted


def _default_eggbot_state_dir(
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    active_env = os.environ if env is None else env
    home_dir = resolve_home(home, active_env)
    xdg = active_env.get("XDG_STATE_HOME", "").strip()
    if not xdg:
        base = home_dir / ".local" / "state"
    elif xdg == "~":
        base = home_dir
    elif xdg.startswith("~/") or (os.sep != "/" and xdg.startswith(f"~{os.sep}")):
        base = Path(os.path.abspath(home_dir / xdg[2:]))
    else:
        base = Path(os.path.abspath(os.path.expanduser(xdg)))
    return base / "eggbots"


def append_routine_run_log(
    state_dir: Path | None = None,
    result: str = "ok",
    note: str = "",
    routine_id: str = DEFAULT_ROUTINE_ID,
    *,
    now_utc: datetime | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Append an Eggbot-compatible runs.jsonl entry."""
    root = reject_symlink_chain(
        state_dir if state_dir is not None else _default_eggbot_state_dir(env, home)
    )
    rid = routine_id.strip()
    if not rid or "/" in rid or "\\" in rid or ".." in rid or "\x00" in rid:
        raise ValueError(f"invalid routine_id: {routine_id!r}")
    log_path = root / rid / "runs.jsonl"
    ref_now = normalize_utc(now_utc)
    entry = {
        "ts": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "result": result.strip().lower() or "ok",
        "note": redact_secrets(note.strip())[:160],
    }
    append_jsonl_nofollow(log_path, entry)
    return log_path


def _call_adapter_scan(
    adapter: HarnessAdapter,
    projects_root: Path,
    memory_dir: Path,
    cutoff: datetime | None,
    *,
    env: Mapping[str, str] | None,
    home: Path | None,
    codex_home: Path | None,
    codex_account: str | None,
    offline_transcripts_dir: Path | None,
) -> ScanBatch:
    kwargs: dict[str, Any] = {}
    if env is not None:
        kwargs["env"] = env
    if home is not None:
        kwargs["home"] = home
    if codex_home is not None:
        kwargs["codex_home"] = codex_home
    if codex_account is not None:
        kwargs["codex_account"] = codex_account
    if offline_transcripts_dir is not None:
        kwargs["offline_transcripts_dir"] = offline_transcripts_dir

    # Filter optional kwargs if a custom mock adapter does not accept **kwargs.
    try:
        sig = inspect.signature(adapter.scan_sessions)
        has_varkw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if not has_varkw:
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    except (TypeError, ValueError):
        pass

    return adapter.scan_sessions(projects_root, memory_dir, cutoff, **kwargs)


def run_dream_scan(
    *,
    memory_dir: Path,
    projects_root: Path,
    harnesses: str = "auto",
    since_hours: int = 24,
    write_telemetry: bool = True,
    now_utc: datetime | None = None,
    adapters: Sequence[HarnessAdapter] | None = None,
    batches: Sequence[ScanBatch] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    codex_account: str | None = None,
    offline_transcripts_dir: Path | None = None,
    state_dir: Path | None = None,
    retry_threshold: int = DEFAULT_RETRY_THRESHOLD,
    audit_spike_threshold: int = AUDIT_SPIKE_THRESHOLD,
) -> dict[str, Any]:
    """Scan all selected harnesses, extract redacted friction signals, and upsert (date, harness) telemetry."""
    if since_hours < 0:
        raise ValueError("since_hours must be >= 0")

    mem_abs = reject_symlink_chain(memory_dir)
    proot_abs = Path(os.path.abspath(os.path.expanduser(projects_root)))
    ref_now = normalize_utc(now_utc)
    cutoff = (ref_now - timedelta(hours=since_hours)) if since_hours > 0 else None
    gen_at = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")
    date_str = ref_now.strftime("%Y-%m-%d")

    if batches is not None:
        scan_batches = list(batches)
    else:
        selected = (
            list(adapters)
            if adapters is not None
            else get_adapters(harnesses, env=env, home=home)
        )
        scan_batches = [
            _call_adapter_scan(
                adapter,
                proot_abs,
                mem_abs,
                cutoff,
                env=env,
                home=home,
                codex_home=codex_home,
                codex_account=codex_account,
                offline_transcripts_dir=offline_transcripts_dir,
            )
            for adapter in selected
        ]

    inbox_items = read_inbox_items(mem_abs)

    session_signals: list[dict[str, Any]] = []
    by_harness: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    partial_discovery = False
    total_projects_scanned = 0
    total_excluded_projects = 0

    for batch in scan_batches:
        hname = batch.harness.strip().lower()
        if not hname:
            raise ValueError("ScanBatch.harness must be non-empty")
        if batch.partial_discovery:
            partial_discovery = True
        for w in batch.warnings:
            warnings.append(f"[{hname}] {redact_secrets(str(w))}")

        h_bucket = by_harness.setdefault(
            hname,
            {
                "harness": hname,
                "projects_scanned": 0,
                "excluded_projects": 0,
                "partial_discovery": False,
                "conversations": 0,
                "corrections": 0,
                "retry_loops": 0,
                "tool_errors": 0,
                "permission_denials": 0,
                "stalls": 0,
                "audit_spikes": 0,
                "has_sessions": False,
            },
        )
        h_bucket["projects_scanned"] += int(batch.projects_scanned or 0)
        h_bucket["excluded_projects"] += int(batch.excluded_projects or 0)
        h_bucket["partial_discovery"] = bool(
            h_bucket["partial_discovery"] or batch.partial_discovery
        )
        total_projects_scanned += int(batch.projects_scanned or 0)
        total_excluded_projects += int(batch.excluded_projects or 0)

        for sess in batch.sessions:
            h_bucket["has_sessions"] = True
            sig = extract_session_signals(
                sess,
                retry_threshold=retry_threshold,
                audit_spike_threshold=audit_spike_threshold,
            )
            session_signals.append(sig)
            h_bucket["conversations"] += 1
            h_bucket["corrections"] += sig["corrections"]
            h_bucket["retry_loops"] += sig["retry_loops"]
            h_bucket["tool_errors"] += sig["tool_errors"]
            h_bucket["permission_denials"] += sig["permission_denials"]
            h_bucket["stalls"] += sig["stalls"]
            h_bucket["audit_spikes"] += 1 if sig["audit_spike"] else 0

    totals = {
        "conversations": sum(h["conversations"] for h in by_harness.values()),
        "corrections": sum(h["corrections"] for h in by_harness.values()),
        "retry_loops": sum(h["retry_loops"] for h in by_harness.values()),
        "tool_errors": sum(h["tool_errors"] for h in by_harness.values()),
        "permission_denials": sum(h["permission_denials"] for h in by_harness.values()),
        "stalls": sum(h["stalls"] for h in by_harness.values()),
        "audit_spikes": sum(h["audit_spikes"] for h in by_harness.values()),
        "inbox_items": len(inbox_items),
    }

    telemetry_path = mem_abs / "metrics" / "daily_telemetry.jsonl"
    runs_path = mem_abs / "metrics" / "runs.jsonl"
    upserted_rows: list[dict[str, Any]] = []
    written_telemetry_path: str | None = None
    written_runs_path: str | None = None

    if write_telemetry:
        ensure_dir_nofollow(mem_abs / "metrics", mode=0o700)
        rows_to_upsert: list[dict[str, Any]] = []
        for hname in sorted(by_harness.keys()):
            hb = by_harness[hname]
            # Do not overwrite earlier same-date telemetry with zeros when a harness was offline/stubbed.
            if hb["partial_discovery"] and not hb["has_sessions"]:
                continue
            rows_to_upsert.append(
                {
                    "date": date_str,
                    "harness": hname,
                    "ts": gen_at,
                    "window_hours": int(since_hours),
                    "projects_scanned": int(hb["projects_scanned"]),
                    "conversations_scanned": int(hb["conversations"]),
                    "corrections": int(hb["corrections"]),
                    "retry_loops": int(hb["retry_loops"]),
                    "tool_errors": int(hb["tool_errors"]),
                    "permission_denials": int(hb["permission_denials"]),
                    "stalls": int(hb["stalls"]),
                    "audit_spikes": int(hb["audit_spikes"]),
                    "inbox_items": len(inbox_items),
                }
            )
        if rows_to_upsert:
            upserted_rows = upsert_daily_telemetry(telemetry_path, rows_to_upsert)
            written_telemetry_path = str(telemetry_path)

        run_entry = {
            "ts": gen_at,
            "date": date_str,
            "harnesses": sorted(by_harness.keys()),
            "conversations": totals["conversations"],
            "partial_discovery": partial_discovery,
            "result": "ok",
            "note": f"harnesses={','.join(sorted(by_harness.keys())) or 'none'} convs={totals['conversations']}",
        }
        append_jsonl_nofollow(runs_path, run_entry)
        written_runs_path = str(runs_path)

        if state_dir is not None:
            append_routine_run_log(
                state_dir=state_dir,
                result="ok",
                note=run_entry["note"],
                now_utc=ref_now,
                env=env,
            )

    clean_by_harness = {
        k: {key: val for key, val in v.items() if key != "has_sessions"}
        for k, v in sorted(by_harness.items())
    }

    return {
        "generated_at": gen_at,
        "date": date_str,
        "window_hours": since_hours,
        "harnesses": sorted(by_harness.keys()),
        "projects_scanned": total_projects_scanned,
        "excluded_projects": total_excluded_projects,
        "partial_discovery": partial_discovery,
        "warnings": warnings,
        "by_harness": clean_by_harness,
        "totals": totals,
        "sessions": session_signals,
        "inbox_items": inbox_items,
        "telemetry_path": written_telemetry_path,
        "telemetry_rows": upserted_rows,
        "run_log_path": written_runs_path,
    }


def render_dream_markdown(report: Mapping[str, Any]) -> str:
    """Render a human-readable Markdown summary of a dream scan report."""
    t = report.get("totals") or {}
    harnesses = ", ".join(report.get("harnesses") or ()) or "none"
    lines = [
        f"# Nightly Dream Scan ({report.get('generated_at', '')}, last {report.get('window_hours', 24)}h)",
        "",
        f"- **Harnesses:** {harnesses}",
        f"- **Projects scanned:** {report.get('projects_scanned', 0)} "
        f"(excluded: {report.get('excluded_projects', 0)})",
        f"- **Conversations:** {t.get('conversations', 0)} | "
        f"**Corrections:** {t.get('corrections', 0)} | "
        f"**Retry loops:** {t.get('retry_loops', 0)} | "
        f"**Tool errors:** {t.get('tool_errors', 0)} | "
        f"**Audit spikes:** {t.get('audit_spikes', 0)} | "
        f"**Inbox items:** {len(report.get('inbox_items') or [])}",
    ]
    warnings = report.get("warnings") or []
    if warnings:
        lines.append(f"- **Warnings:** {'; '.join(str(w) for w in warnings)}")
    lines.append("")
    inbox = report.get("inbox_items") or []
    if inbox:
        lines.append("## Inbox Items")
        for item in inbox:
            lines.append(f"- {item}")
        lines.append("")
    return "\n".join(lines)
