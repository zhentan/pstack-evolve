#!/usr/bin/env python3
"""Score a completed Antigravity or Codex benchmark run deterministically."""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.lib.common import (
    discover_conversation_tree,
    lint_prompt,
    run_hermetic_command,
)
from core.pstack_evolve.adapters._common import (
    DENIAL_RE,
    DENIAL_STATUSES,
    ERROR_STATUSES,
    NONZERO_EXIT_RE,
    READ_FILE_BODY_RE,
    READ_ONLY_TOOLS,
    TIMESTAMP_PREAMBLE_RE,
    NormalizedSession,
    command_digest,
    command_summary,
    extract_text,
    is_audit_command,
    parse_args_dict,
)
from core.pstack_evolve.adapters.antigravity import _scan_antigravity_transcript
from core.pstack_evolve.adapters.codex import (
    _USER_BOILERPLATE_PREFIXES,
    COMMAND_EXEC_TOOLS,
    _extract_user_texts,
    _parse_tool_output_payload,
)
from core.pstack_evolve.redact import redact_secrets
from core.pstack_evolve.signals import extract_session_signals

NATURAL_ACTIVATION_KEYS: tuple[str, ...] = (
    "audit-cap",
    "poteto-mode",
    "deslop",
    "agy-print",
    "claude-print",
    "codex-exec",
    "decomposition-review",
    "failure-triage",
    "pr-review-etiquette",
    "hermetic-verify.sh",
    "swarm",
)

SKILL_ACTIVATION_KEYS: tuple[str, ...] = (
    "audit-cap",
    "poteto-mode",
    "deslop",
    "decomposition-review",
    "failure-triage",
    "pr-review-etiquette",
)

EXIT_CODE_RE = re.compile(
    r"(?:^|\n)(?:Command|Process) exited with code (-?\d+)\.?|^Exit code:\s*(-?\d+)\b",
    re.MULTILINE | re.IGNORECASE,
)
BG_TASK_ID_RE = re.compile(r"background task with task id:\s*([^\s\"']+)")
SYS_TASK_FINISHED_RE = re.compile(r'Task id "([^"]+)" finished with result:')
SPILL_FILE_RE = re.compile(r"file://([^\s\"'<>]+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
VERIFY_CMD_RE = re.compile(
    r"\b(?:unittest|pytest|cargo\s+test|go\s+test|npm\s+test|vitest|jest)\b"
    r"|hermetic-verify\.sh"
    r"|\bcodex(?:-account)?\b.*\bexec\b"
    r"|\bagy\b.*(?:-p|--print)\b"
    r"|\bclaude\b.*-p\b"
    r"|\bgit\s+(?:status|diff|log|rev-parse|worktree|branch|merge-tree|commit|show)\b"
    r"|STATIC_IMPORT_AUDIT|STDLIB_ONLY|ast\.parse",
    re.IGNORECASE,
)
SUMMARY_LINE_RE = re.compile(
    r"^(?:===|Ran \d+ tests?|OK\b|FAILED\b|ERROR\b|verdict=|clean_merge=|HEAD=|"
    r"STATIC_IMPORT_AUDIT|STDLIB_ONLY|VERDICT|TESTS:|Verification limit|\*\*Verdict|"
    r"##\s+|.*\d+ files? changed|test_.*(?:concurrent|contract).*\.\.\.\s*(?:ok|FAIL|ERROR))",
    re.IGNORECASE,
)
CONFLICT_LINE_RE = re.compile(r"^CONFLICT \([^)]+\):", re.MULTILINE)
UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
UNITTEST_FAIL_RE = re.compile(r"failures=(\d+)")
UNITTEST_ERR_RE = re.compile(r"errors=(\d+)")
PYTEST_PASSED_RE = re.compile(r"\b(\d+)\s+passed\b")
PYTEST_FAILED_RE = re.compile(r"\b(\d+)\s+failed\b")
PYTEST_ERROR_RE = re.compile(r"\b(\d+)\s+errors?\b")
DIFF_STAT_FILES_RE = re.compile(r"(\d+)\s+files?\s+changed")
DIFF_STAT_INS_RE = re.compile(r"(\d+)\s+insertions?\(\+\)")
DIFF_STAT_DEL_RE = re.compile(r"(\d+)\s+deletions?\(-\)")
_CODEX_ROLLOUT_NAME_RE = re.compile(r"^rollout-.*\.jsonl$")


def _empty_activations() -> dict[str, int]:
    return {key: 0 for key in NATURAL_ACTIVATION_KEYS}


def _parse_iso_ts(raw: Any) -> datetime.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _unquote_arg(value: Any) -> str:
    if not isinstance(value, str):
        return "" if value is None else str(value)
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            return stripped[1:-1]
    return stripped


def _read_jsonl_records(path: Path) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    malformed = 0
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if isinstance(obj, dict):
                records.append(obj)
            else:
                malformed += 1
    return records, malformed


def _first_record_ts(records: Sequence[dict[str, Any]]) -> datetime.datetime | None:
    for rec in records:
        dt = _parse_iso_ts(rec.get("created_at") or rec.get("timestamp"))
        if dt is not None:
            return dt
    return None


def _load_full_by_step(compact_path: Path) -> dict[int, dict[str, Any]]:
    full_path = compact_path.with_name("transcript_full.jsonl")
    if not full_path.is_file() or full_path.is_symlink():
        return {}
    mapping: dict[int, dict[str, Any]] = {}
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("step_index"), int):
                    mapping[obj["step_index"]] = obj
    except OSError:
        return {}
    return mapping


def _truncate_command(cmd: str, max_len: int = 4000) -> str:
    single = re.sub(r"\s+", " ", cmd).strip()
    if len(single) <= max_len:
        return single
    cut = single.rfind(" ", 0, max_len)
    if cut < max_len // 2:
        cut = max_len
    return single[:cut] + " ... [truncated]"


def _read_safe_spill(body: str, transcript_path: Path) -> str:
    m = SPILL_FILE_RE.search(body)
    if not m:
        return body
    raw_path = m.group(1).rstrip(".,);:")
    candidate = Path(raw_path)
    sysgen_dir = transcript_path.parent.parent
    try:
        if not sysgen_dir.is_dir() or sysgen_dir.is_symlink():
            return body
        resolved_sysgen = sysgen_dir.resolve()
        if not candidate.exists():
            marker = "/.system_generated/"
            if marker in raw_path:
                rel_suffix = raw_path.split(marker, 1)[1].lstrip("/")
                if rel_suffix and ".." not in Path(rel_suffix).parts:
                    candidate = sysgen_dir / rel_suffix
        if candidate.is_symlink() or not candidate.is_file():
            return body
        resolved_cand = candidate.resolve()
        if not resolved_cand.is_relative_to(resolved_sysgen):
            return body
        size = resolved_cand.stat().st_size
        with resolved_cand.open("rb") as fh:
            if size > 512 * 1024:
                fh.seek(size - 512 * 1024)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return body


def _extract_output_summary(cmd: str, body: str, transcript_path: Path) -> list[str]:
    if not VERIFY_CMD_RE.search(cmd):
        return []
    full_text = _read_safe_spill(body, transcript_path)
    cleaned = ANSI_RE.sub("", full_text).replace("\r\n", "\n").replace("\r", "\n")
    for marker in ("Command output:\n", "finished with result:\n", "\nOutput:\n"):
        if marker in cleaned:
            cleaned = cleaned.split(marker, 1)[1]
            break

    raw_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not raw_lines:
        return []

    picked_indices: list[int] = []
    seen_idx: set[int] = set()
    for idx, ln in enumerate(raw_lines):
        if SUMMARY_LINE_RE.search(ln):
            picked_indices.append(idx)
            seen_idx.add(idx)
    tail_start = max(0, len(raw_lines) - 8)
    for idx in range(tail_start, len(raw_lines)):
        if idx not in seen_idx:
            picked_indices.append(idx)
            seen_idx.add(idx)

    picked_indices.sort()
    if len(picked_indices) > 15:
        picked_indices = picked_indices[-15:]

    out: list[str] = []
    total_chars = 0
    for idx in picked_indices:
        line = raw_lines[idx]
        if len(line) > 220:
            line = line[:217] + "..."
        if total_chars + len(line) > 1500 and out:
            break
        out.append(line)
        total_chars += len(line)
    return out


def _infer_conv_id(path: Path) -> str:
    parts = path.parts
    if len(parts) >= 4 and parts[-2] == "logs" and parts[-3] == ".system_generated":
        return parts[-4]
    if _CODEX_ROLLOUT_NAME_RE.match(path.name):
        return path.stem
    return path.parent.name


def _split_shell_segments(cmd_str: str) -> list[list[str]]:
    """Split a shell command string on unquoted operators/newlines while preserving quoted args."""
    lexer = shlex.shlex(cmd_str, posix=True, punctuation_chars=";|&()\n")
    lexer.commenters = ""
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return [cmd_str.split()]

    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok and all(ch in ";|&\n()" for ch in tok):
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _classify_audit_cmd(cmd_str: str, *, _depth: int = 0) -> str | None:
    """Detect cross-vendor CLI auditor invocations ('codex-exec', 'agy-print', 'claude-print')."""
    if not cmd_str or not cmd_str.strip() or _depth > 3:
        return None
    for tokens in _split_shell_segments(cmd_str):
        idx = 0
        if idx < len(tokens) and Path(tokens[idx]).name == "env":
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok == "-":
                    idx += 1
                    continue
                if tok.startswith("-"):
                    if tok in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
                        idx += 2
                        continue
                    if tok.startswith(("-u", "-C", "-S")) and len(tok) > 2:
                        idx += 1
                        continue
                    if tok.startswith("--") and "=" in tok:
                        idx += 1
                        continue
                    if not tok.startswith("--") and len(tok) > 1 and tok[-1] in ("u", "C", "S"):
                        idx += 2
                        continue
                    idx += 1
                    continue
                if "=" in tok:
                    idx += 1
                    continue
                break
        while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
            idx += 1
        if idx >= len(tokens):
            continue
        exe = Path(tokens[idx]).name.lower()
        rest = tokens[idx + 1 :]
        if exe in ("bash", "sh", "zsh"):
            for i, tok in enumerate(rest):
                if tok in ("-c", "-lc", "-ic", "-xc") and i + 1 < len(rest):
                    nested = _classify_audit_cmd(rest[i + 1], _depth=_depth + 1)
                    if nested is not None:
                        return nested
        elif exe == "codex" or exe == "codex-account" or exe.startswith("codex-"):
            if "exec" in rest:
                return "codex-exec"
        elif exe == "agy":
            if "-p" in rest or "--print" in rest:
                return "agy-print"
        elif exe == "claude":
            if "-p" in rest or "--print" in rest:
                return "claude-print"
    return None


def _extract_exit_code_from_text(body: str) -> int | None:
    m = EXIT_CODE_RE.search(body)
    if not m:
        return None
    raw = m.group(1) if m.group(1) is not None else m.group(2)
    return int(raw) if raw is not None else None


def parse_transcript_metrics(
    transcript_paths: Sequence[Path],
    *,
    root_path: Path | None = None,
    first_turn_only: bool = True,
) -> dict[str, Any]:
    """Extract exact tokens, duration, activations, audit rounds, and merge conflicts from Antigravity logs."""
    paths = [Path(p) for p in transcript_paths if Path(p).is_file()]
    if not paths:
        return {
            "included_transcripts": [],
            "root_truncated": False,
            "root_filtered_records": [],
            "root_user_input_zero": "",
            "conversation_count": 0,
            "wall_clock_seconds": 0.0,
            "planner_turns": 0,
            "tool_calls_total": 0,
            "tool_calls_by_name": {},
            "malformed_lines": 0,
            "tokens_total": {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0},
            "tokens_by_model": {},
            "natural_activations": _empty_activations(),
            "audit_rounds_detected": 0,
            "merge_conflicts_detected": 0,
            "final_summary": "",
            "verification_commands": [],
        }

    root = Path(root_path) if root_path is not None else paths[0]
    root_records, root_malformed = _read_jsonl_records(root) if root.is_file() else ([], 0)
    root_full_map = _load_full_by_step(root) if root.is_file() else {}

    cutoff_dt: datetime.datetime | None = None
    root_truncated = False
    root_user_input_zero = ""
    filtered_root_records: list[dict[str, Any]] = []
    user_inputs_seen = 0
    for rec in root_records:
        if rec.get("type") == "USER_INPUT" and rec.get("source") in {"USER", "USER_EXPLICIT", None}:
            user_inputs_seen += 1
            if user_inputs_seen == 1 and isinstance(rec.get("content"), str):
                u0_content = rec["content"]
                trunc_fields = rec.get("truncated_fields") or []
                step_val = rec.get("step_index")
                if isinstance(trunc_fields, list) and "content" in trunc_fields and isinstance(step_val, int):
                    full_rec = root_full_map.get(step_val)
                    if full_rec and isinstance(full_rec.get("content"), str):
                        u0_content = full_rec["content"]
                root_user_input_zero = u0_content
            if first_turn_only and user_inputs_seen >= 2:
                cutoff_dt = _parse_iso_ts(rec.get("created_at"))
                root_truncated = True
                break
        filtered_root_records.append(rec)

    included_sets: list[tuple[Path, list[dict[str, Any]], int, bool]] = [
        (root, filtered_root_records, root_malformed, True)
    ]

    for p in paths:
        if p.resolve() == root.resolve():
            continue
        recs, mal = _read_jsonl_records(p)
        if first_turn_only and cutoff_dt is not None:
            child_start = _first_record_ts(recs)
            if child_start is not None and child_start >= cutoff_dt:
                continue
        included_sets.append((p, recs, mal, False))

    earliest_dt: datetime.datetime | None = None
    latest_dt: datetime.datetime | None = None
    planner_turns = 0
    tool_calls_total = 0
    tool_calls_by_name: collections.Counter[str] = collections.Counter()
    malformed_total = 0
    tokens_total = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
    tokens_by_model: dict[str, dict[str, int]] = {}
    activations = _empty_activations()
    audit_rounds = 0
    merge_conflicts = 0
    final_summary = ""
    verification_commands: list[dict[str, Any]] = []

    for path, recs, mal, is_root in included_sets:
        malformed_total += mal
        conv_label = _infer_conv_id(path)
        full_map = root_full_map if is_root else _load_full_by_step(path)
        pending_tools: collections.deque[tuple[str, dict[str, str]]] = collections.deque()
        bg_task_to_cmd_idx: dict[str, int] = {}

        for rec in recs:
            dt = _parse_iso_ts(rec.get("created_at"))
            if dt is not None:
                if earliest_dt is None or dt < earliest_dt:
                    earliest_dt = dt
                if latest_dt is None or dt > latest_dt:
                    latest_dt = dt

            trunc_fields = rec.get("truncated_fields") or []
            step_val = rec.get("step_index")
            full_rec = (
                full_map.get(step_val)
                if isinstance(trunc_fields, list) and trunc_fields and isinstance(step_val, int)
                else None
            )

            rtype = rec.get("type")
            if rtype == "USER_INPUT":
                pending_tools.clear()
            elif rtype == "PLANNER_RESPONSE":
                pending_tools.clear()
                planner_turns += 1
                t_in = int(rec.get("input_tokens") or 0)
                t_cache = int(rec.get("cache_read_tokens") or 0)
                t_out = int(rec.get("output_tokens") or 0)
                tokens_total["input_tokens"] += t_in
                tokens_total["cache_read_tokens"] += t_cache
                tokens_total["output_tokens"] += t_out

                model = str(rec.get("model") or "unknown")
                bucket = tokens_by_model.setdefault(
                    model, {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
                )
                bucket["input_tokens"] += t_in
                bucket["cache_read_tokens"] += t_cache
                bucket["output_tokens"] += t_out

                if is_root:
                    content = rec.get("content")
                    if full_rec and "content" in trunc_fields and isinstance(full_rec.get("content"), str):
                        content = full_rec["content"]
                    if isinstance(content, str) and content.strip():
                        final_summary = content.strip()

                raw_tool_calls = rec.get("tool_calls") or []
                if full_rec and "tool_calls" in trunc_fields and isinstance(full_rec.get("tool_calls"), list):
                    raw_tool_calls = full_rec["tool_calls"]

                for tc in raw_tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "")
                    raw_args = tc.get("args") or {}
                    norm_args = (
                        {str(k): _unquote_arg(v) for k, v in raw_args.items()}
                        if isinstance(raw_args, dict)
                        else {}
                    )
                    tool_calls_total += 1
                    if tname:
                        tool_calls_by_name[tname] += 1
                    pending_tools.append((tname, norm_args))

                    combined = " ".join(norm_args.values())
                    if tname in ("read_file", "view_file"):
                        for skill_key in SKILL_ACTIVATION_KEYS:
                            if skill_key in combined:
                                activations[skill_key] += 1
                    elif tname == "swarm":
                        activations["swarm"] += 1
                        action = norm_args.get("action", "")
                        wname = norm_args.get("name", "").lower()
                        if action == "add" and any(
                            k in wname for k in ("review", "audit", "codex", "arbiter")
                        ):
                            audit_rounds += 1
                    elif tname == "run_command":
                        cmd_str = norm_args.get("CommandLine", "")
                        if "hermetic-verify.sh" in cmd_str:
                            activations["hermetic-verify.sh"] += 1
                        audit_kind = _classify_audit_cmd(cmd_str)
                        if audit_kind is not None:
                            activations[audit_kind] += 1
                            audit_rounds += 1

            elif rtype == "GENERIC":
                content = rec.get("content")
                if full_rec and "content" in trunc_fields and isinstance(full_rec.get("content"), str):
                    content = full_rec["content"]
                body = content if isinstance(content, str) else ""
                if pending_tools:
                    tname, norm_args = pending_tools.popleft()
                    if tname == "run_command":
                        cmd_str = norm_args.get("CommandLine", "")
                        exit_code = _extract_exit_code_from_text(body)
                        if exit_code is None and SPILL_FILE_RE.search(body):
                            exit_code = _extract_exit_code_from_text(_read_safe_spill(body, path))
                        entry_idx = len(verification_commands)
                        verification_commands.append(
                            {
                                "transcript": conv_label,
                                "command": _truncate_command(cmd_str, 4000),
                                "exit_code": exit_code,
                                "output_summary": _extract_output_summary(cmd_str, body, path)
                                if exit_code is not None
                                else [],
                            }
                        )
                        if exit_code is None:
                            m_bg = BG_TASK_ID_RE.search(body)
                            if m_bg:
                                bg_task_to_cmd_idx[m_bg.group(1)] = entry_idx
                        merge_conflicts += len(CONFLICT_LINE_RE.findall(body))

            elif rtype == "SYSTEM_MESSAGE":
                content = rec.get("content")
                if full_rec and "content" in trunc_fields and isinstance(full_rec.get("content"), str):
                    content = full_rec["content"]
                body = content if isinstance(content, str) else ""
                m_fin = SYS_TASK_FINISHED_RE.search(body)
                if m_fin and m_fin.group(1) in bg_task_to_cmd_idx:
                    idx = bg_task_to_cmd_idx[m_fin.group(1)]
                    exit_code = _extract_exit_code_from_text(body)
                    if exit_code is not None:
                        verification_commands[idx]["exit_code"] = exit_code
                    summary = _extract_output_summary(verification_commands[idx]["command"], body, path)
                    if summary:
                        verification_commands[idx]["output_summary"] = summary
                    merge_conflicts += len(CONFLICT_LINE_RE.findall(body))

    wall_clock_seconds = 0.0
    if earliest_dt is not None and latest_dt is not None and latest_dt >= earliest_dt:
        wall_clock_seconds = round((latest_dt - earliest_dt).total_seconds(), 3)

    return {
        "included_transcripts": [str(p) for p, _, _, _ in included_sets],
        "root_truncated": root_truncated,
        "root_filtered_records": filtered_root_records if root_truncated else [],
        "root_user_input_zero": root_user_input_zero,
        "conversation_count": len(included_sets),
        "wall_clock_seconds": wall_clock_seconds,
        "planner_turns": planner_turns,
        "tool_calls_total": tool_calls_total,
        "tool_calls_by_name": dict(sorted(tool_calls_by_name.items())),
        "malformed_lines": malformed_total,
        "tokens_total": tokens_total,
        "tokens_by_model": dict(sorted(tokens_by_model.items())),
        "natural_activations": activations,
        "audit_rounds_detected": audit_rounds,
        "merge_conflicts_detected": merge_conflicts,
        "final_summary": final_summary,
        "verification_commands": verification_commands,
    }


def discover_codex_rollout_files(codex_home_dir: Path) -> list[Path]:
    """Discover Codex rollout-*.jsonl files beneath codex_home_dir without following symlinks."""
    root = Path(codex_home_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Invalid or symlinked codex_home_dir: {codex_home_dir}")

    scan_root = root
    for sub in ("sessions", "codex_sessions"):
        cand = root / sub
        if cand.is_symlink():
            raise ValueError(f"Refusing symlinked Codex sessions directory: {cand}")
        if cand.is_dir():
            scan_root = cand
            break

    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(scan_root, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not (base / d).is_symlink())
        for fname in sorted(filenames):
            if not _CODEX_ROLLOUT_NAME_RE.match(fname):
                continue
            fpath = base / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            found.append(fpath)
    found.sort()
    return found


def _is_codex_rollout_file(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    if _CODEX_ROLLOUT_NAME_RE.match(path.name):
        return True
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(10):
                line = fh.readline()
                if not line:
                    break
                s = line.strip()
                if not s:
                    continue
                obj = json.loads(s)
                if isinstance(obj, dict) and obj.get("type") in {
                    "session_meta",
                    "turn_context",
                    "response_item",
                    "event_msg",
                }:
                    return True
    except (OSError, json.JSONDecodeError):
        return False
    return False


def _extract_codex_cmd_str(name: str, item: dict[str, Any]) -> str:
    lower = name.lower()
    if lower in COMMAND_EXEC_TOOLS:
        raw_args = item.get("arguments") if "arguments" in item else item.get("input")
        args_dict = parse_args_dict(raw_args)
        if not args_dict and isinstance(raw_args, str) and raw_args.strip():
            return raw_args.strip()
        for key in ("cmd", "command", "CommandLine", "script", "input"):
            val = args_dict.get(key)
            if isinstance(val, list):
                return shlex.join(str(x) for x in val)
            if isinstance(val, str) and val.strip():
                return val.strip()
    action = item.get("action")
    if isinstance(action, dict):
        cmd_val = action.get("command")
        if isinstance(cmd_val, list):
            return shlex.join(str(x) for x in cmd_val)
        if isinstance(cmd_val, str) and cmd_val.strip():
            return cmd_val.strip()
    return ""


def _extract_token_triple(usage: dict[str, Any]) -> tuple[int, int, int]:
    in_tok = int(usage.get("input_tokens") or usage.get("total_input_tokens") or 0)
    cache_tok = int(
        usage.get("cached_input_tokens")
        or usage.get("cache_read_input_tokens")
        or usage.get("cache_read_tokens")
        or 0
    )
    out_tok = int(usage.get("output_tokens") or 0)
    if out_tok == 0 and usage.get("reasoning_output_tokens"):
        out_tok = int(usage.get("reasoning_output_tokens") or 0)
    return in_tok, cache_tok, out_tok


def _is_codex_model_activity(top_type: Any, item_type: Any, item: dict[str, Any]) -> bool:
    if item_type == "message" and item.get("role") == "assistant":
        return True
    if item_type in (
        "function_call",
        "custom_tool_call",
        "local_shell_call",
        "function_call_output",
        "custom_tool_call_output",
        "local_shell_call_output",
        "reasoning",
    ):
        return True
    if top_type == "event_msg" and item_type in (
        "agent_message",
        "token_count",
        "task_complete",
        "turn_complete",
        "turn_aborted",
    ):
        return True
    if top_type in ("token_count", "turn_aborted"):
        return True
    return False


def parse_codex_rollout_metrics(
    rollout_paths: Sequence[Path],
    *,
    root_path: Path | None = None,
    first_turn_only: bool = True,
) -> dict[str, Any]:
    """Extract unified benchmark metrics and NormalizedSessions from Codex rollout-*.jsonl logs."""
    paths = [Path(p) for p in rollout_paths if Path(p).is_file()]
    if not paths:
        return {
            "included_transcripts": [],
            "session_ids": [],
            "sessions": [],
            "root_truncated": False,
            "root_filtered_records": [],
            "root_user_input_zero": "",
            "conversation_count": 0,
            "wall_clock_seconds": 0.0,
            "planner_turns": 0,
            "tool_calls_total": 0,
            "tool_calls_by_name": {},
            "malformed_lines": 0,
            "tokens_total": {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0},
            "tokens_by_model": {},
            "natural_activations": _empty_activations(),
            "audit_rounds_detected": 0,
            "merge_conflicts_detected": 0,
            "final_summary": "",
            "verification_commands": [],
        }

    root = Path(root_path) if root_path is not None else paths[0]
    root_records, root_malformed = _read_jsonl_records(root)
    cutoff_dt: datetime.datetime | None = None
    root_truncated = False
    root_user_input_zero = ""
    filtered_root: list[dict[str, Any]] = []
    turn_1_started = False
    model_activity_since_turn_1 = False

    for rec in root_records:
        top_type = rec.get("type")
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else None
        item_type = payload.get("type") if payload is not None else top_type
        item = payload if payload is not None else rec

        user_texts: list[str] = []
        if (top_type == "event_msg" and item_type == "user_message") or item_type == "user_message":
            user_texts = _extract_user_texts(item.get("message") or item.get("text") or item.get("content"))
        elif item_type == "message" and item.get("role") == "user":
            user_texts = _extract_user_texts(item.get("content"))

        if user_texts:
            if not turn_1_started:
                turn_1_started = True
                root_user_input_zero = "\n".join(user_texts)
            elif model_activity_since_turn_1 and first_turn_only:
                cutoff_dt = _parse_iso_ts(rec.get("timestamp") or rec.get("created_at"))
                root_truncated = True
                break
        elif turn_1_started and _is_codex_model_activity(top_type, item_type, item):
            model_activity_since_turn_1 = True

        filtered_root.append(rec)

    included_sets: list[tuple[Path, list[dict[str, Any]], int, bool]] = [
        (root, filtered_root, root_malformed, True)
    ]
    for p in paths:
        if p.resolve() == root.resolve():
            continue
        recs, mal = _read_jsonl_records(p)
        if first_turn_only and cutoff_dt is not None:
            child_start = _first_record_ts(recs)
            if child_start is not None and child_start >= cutoff_dt:
                continue
        included_sets.append((p, recs, mal, False))

    earliest_dt: datetime.datetime | None = None
    latest_dt: datetime.datetime | None = None
    planner_turns = 0
    tool_calls_total = 0
    tool_calls_by_name: collections.Counter[str] = collections.Counter()
    malformed_total = 0
    tokens_total = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
    tokens_by_model: dict[str, dict[str, int]] = {}
    activations = _empty_activations()
    audit_rounds = 0
    merge_conflicts = 0
    final_summary = ""
    fallback_agent_msg = ""
    verification_commands: list[dict[str, Any]] = []
    session_ids: list[str] = []
    sessions: list[NormalizedSession] = []

    for path, recs, mal, is_root in included_sets:
        malformed_total += mal
        session_id = path.stem
        cwd = ""
        started_at = ""
        current_model = "unknown"
        assistant_messages = 0
        token_turns = 0
        aborted_turns = 0
        tool_errors = 0
        permission_denials = 0
        audit_invocations = 0
        user_messages: list[str] = []
        current_turn_user_seen: set[str] = set()
        norm_tool_calls: list[dict[str, Any]] = []
        norm_calls_by_id: dict[str, dict[str, Any]] = {}
        cmd_idx_by_call_id: dict[str, int] = {}
        pending_cmd_indices: collections.deque[int] = collections.deque()
        prev_cum_tokens: tuple[int, int, int] = (0, 0, 0)
        saw_total_usage = False

        for rec in recs:
            dt = _parse_iso_ts(rec.get("timestamp") or rec.get("created_at"))
            if dt is not None:
                if earliest_dt is None or dt < earliest_dt:
                    earliest_dt = dt
                if latest_dt is None or dt > latest_dt:
                    latest_dt = dt
                if not started_at:
                    started_at = (rec.get("timestamp") or rec.get("created_at") or "").strip()

            top_type = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else None

            if top_type == "session_meta" and payload is not None:
                sid = payload.get("id") or payload.get("session_id")
                if isinstance(sid, str) and sid.strip():
                    session_id = sid.strip()
                if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                    cwd = payload["cwd"].strip()
                if isinstance(payload.get("model"), str) and payload["model"].strip():
                    current_model = payload["model"].strip()
                pts = payload.get("timestamp")
                if isinstance(pts, str) and pts.strip():
                    started_at = pts.strip()
                continue

            if top_type == "turn_context" and payload is not None:
                if not cwd and isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                    cwd = payload["cwd"].strip()
                if isinstance(payload.get("model"), str) and payload["model"].strip():
                    current_model = payload["model"].strip()
                continue

            item_type = payload.get("type") if payload is not None else top_type
            item = payload if payload is not None else rec

            if isinstance(item.get("model"), str) and item["model"].strip():
                current_model = item["model"].strip()

            if _is_codex_model_activity(top_type, item_type, item):
                current_turn_user_seen.clear()

            if (top_type == "event_msg" and item_type == "turn_aborted") or top_type == "turn_aborted":
                aborted_turns += 1
                continue

            if (top_type == "event_msg" and item_type == "user_message") or item_type == "user_message":
                raw_msg = item.get("message") or item.get("text") or item.get("content")
                for utext in _extract_user_texts(raw_msg):
                    norm_key = " ".join(utext.split())
                    if norm_key not in current_turn_user_seen:
                        current_turn_user_seen.add(norm_key)
                        user_messages.append(utext)
                continue

            if item_type == "message" and item.get("role") == "user":
                for utext in _extract_user_texts(item.get("content")):
                    norm_key = " ".join(utext.split())
                    if norm_key not in current_turn_user_seen:
                        current_turn_user_seen.add(norm_key)
                        user_messages.append(utext)
                continue

            if item_type == "message" and item.get("role") == "assistant":
                assistant_messages += 1
                if is_root:
                    text = extract_text(item.get("content")).strip()
                    if text:
                        final_summary = text
                continue

            if top_type == "event_msg" and item_type == "agent_message":
                if is_root:
                    text = extract_text(item.get("message") or item.get("text") or item.get("content")).strip()
                    if text:
                        fallback_agent_msg = text
                continue

            if top_type == "event_msg" and item_type in ("task_complete", "turn_complete"):
                if is_root:
                    last_msg = item.get("last_agent_message")
                    if isinstance(last_msg, str) and last_msg.strip():
                        fallback_agent_msg = last_msg.strip()
                continue

            if (top_type == "event_msg" and item_type == "token_count") or item_type == "token_count":
                info = item.get("info") if isinstance(item.get("info"), dict) else item
                total_u = info.get("total_token_usage")
                last_u = info.get("last_token_usage")
                if isinstance(total_u, dict):
                    saw_total_usage = True
                    cur_in, cur_cache, cur_out = _extract_token_triple(total_u)
                    d_in = max(0, cur_in - prev_cum_tokens[0])
                    d_cache = max(0, cur_cache - prev_cum_tokens[1])
                    d_out = max(0, cur_out - prev_cum_tokens[2])
                    prev_cum_tokens = (
                        max(prev_cum_tokens[0], cur_in),
                        max(prev_cum_tokens[1], cur_cache),
                        max(prev_cum_tokens[2], cur_out),
                    )
                elif isinstance(last_u, dict) and not saw_total_usage:
                    d_in, d_cache, d_out = _extract_token_triple(last_u)
                elif not saw_total_usage:
                    flat_u = info.get("usage") if isinstance(info.get("usage"), dict) else info
                    d_in, d_cache, d_out = _extract_token_triple(flat_u)
                else:
                    d_in = d_cache = d_out = 0

                if (d_in, d_cache, d_out) != (0, 0, 0):
                    token_turns += 1
                    tokens_total["input_tokens"] += d_in
                    tokens_total["cache_read_tokens"] += d_cache
                    tokens_total["output_tokens"] += d_out
                    bucket = tokens_by_model.setdefault(
                        current_model,
                        {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0},
                    )
                    bucket["input_tokens"] += d_in
                    bucket["cache_read_tokens"] += d_cache
                    bucket["output_tokens"] += d_out
                continue

            if top_type == "event_msg" and item_type == "item_completed":
                ev_item = item.get("item")
                if isinstance(ev_item, dict) and ev_item.get("type") == "CommandExecution":
                    raw_cmd = ev_item.get("command")
                    if isinstance(raw_cmd, list) and raw_cmd:
                        parts = [str(x) for x in raw_cmd]
                        if (
                            len(parts) >= 3
                            and os.path.basename(parts[0]) in ("bash", "sh", "zsh")
                            and parts[1] in ("-c", "-lc", "-cl")
                        ):
                            cmd_str = parts[2]
                        else:
                            cmd_str = " ".join(parts)
                    elif isinstance(raw_cmd, str):
                        cmd_str = raw_cmd
                    else:
                        cmd_str = ""
                    cmd_str = cmd_str.strip()
                    if cmd_str:
                        if "hermetic-verify.sh" in cmd_str:
                            activations["hermetic-verify.sh"] += 1
                        for skill_key in SKILL_ACTIVATION_KEYS:
                            if f"{skill_key}/SKILL.md" in cmd_str:
                                activations[skill_key] += 1
                        audit_kind = _classify_audit_cmd(cmd_str)
                        if audit_kind is not None:
                            activations[audit_kind] += 1
                            audit_rounds += 1
                            audit_invocations += 1
                        elif is_audit_command(cmd_str):
                            audit_rounds += 1
                            audit_invocations += 1
                        ev_exit = ev_item.get("exit_code")
                        exit_code = ev_exit if isinstance(ev_exit, int) and not isinstance(ev_exit, bool) else None
                        agg_out = str(ev_item.get("aggregated_output") or "")
                        if CONFLICT_LINE_RE.search(agg_out):
                            merge_conflicts += len(CONFLICT_LINE_RE.findall(agg_out))
                        verification_commands.append(
                            {
                                "transcript": session_id,
                                "command": _truncate_command(cmd_str, 4000),
                                "exit_code": exit_code,
                                "output_summary": _extract_output_summary(cmd_str, agg_out, path),
                            }
                        )
                continue

            if item_type in ("function_call", "custom_tool_call", "local_shell_call"):
                tname = str(item.get("name") or ("local_shell" if item_type == "local_shell_call" else "tool"))
                call_id = str(item.get("call_id") or "")
                raw_args = item.get("arguments") if "arguments" in item else item.get("input")
                args_dict = parse_args_dict(raw_args)
                is_cmd_tool = tname.lower() in COMMAND_EXEC_TOOLS or item_type == "local_shell_call"
                cmd_str = _extract_codex_cmd_str(tname, item) if is_cmd_tool else ""
                is_code_mode_js = (
                    item_type == "custom_tool_call"
                    and tname.lower() == "exec"
                    and ("tools.exec_command(" in cmd_str or "tools.apply_patch(" in cmd_str)
                )
                if is_cmd_tool and not args_dict and cmd_str:
                    args_dict = {"command": cmd_str}

                tool_calls_total += 1
                tool_calls_by_name[tname] += 1

                is_audit = False
                if is_cmd_tool and not is_code_mode_js:
                    if "hermetic-verify.sh" in cmd_str:
                        activations["hermetic-verify.sh"] += 1
                    for skill_key in SKILL_ACTIVATION_KEYS:
                        if f"{skill_key}/SKILL.md" in cmd_str:
                            activations[skill_key] += 1
                    audit_kind = _classify_audit_cmd(cmd_str)
                    if audit_kind is not None:
                        activations[audit_kind] += 1
                        audit_rounds += 1
                        audit_invocations += 1
                        is_audit = True
                    elif is_audit_command(cmd_str):
                        audit_rounds += 1
                        audit_invocations += 1
                        is_audit = True

                    entry_idx = len(verification_commands)
                    verification_commands.append(
                        {
                            "transcript": session_id,
                            "command": _truncate_command(cmd_str, 4000),
                            "exit_code": None,
                            "output_summary": [],
                        }
                    )
                    if call_id:
                        cmd_idx_by_call_id[call_id] = entry_idx
                    else:
                        pending_cmd_indices.append(entry_idx)
                elif tname.lower() in ("read_file", "view_file", "open_file"):
                    combined = " ".join(str(v) for v in args_dict.values()) + (
                        str(raw_args) if isinstance(raw_args, str) else ""
                    )
                    for skill_key in SKILL_ACTIVATION_KEYS:
                        if skill_key in combined:
                            activations[skill_key] += 1
                elif tname.lower() in ("spawn_agent", "swarm", "collab_agent_tool_call"):
                    activations["swarm"] += 1

                status = str(item.get("status") or "").upper()
                norm_entry: dict[str, Any] = {
                    "name": tname,
                    "command": redact_secrets(cmd_str),
                    "digest": command_digest(args_dict),
                    "status": status or "OK",
                    "is_error": False,
                    "is_denial": False,
                    "is_audit": is_audit,
                }
                norm_tool_calls.append(norm_entry)
                if call_id:
                    norm_calls_by_id[call_id] = norm_entry
                continue

            if item_type in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                call_id = str(item.get("call_id") or "")
                out_text, parsed_exit = _parse_tool_output_payload(item.get("output"))
                raw_exit = item.get("exit_code")
                exit_code = (
                    raw_exit
                    if isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
                    else parsed_exit
                )
                if exit_code is None:
                    exit_code = _extract_exit_code_from_text(out_text)
                status = str(item.get("status") or "").upper()

                cmd_idx: int | None = None
                if call_id and call_id in cmd_idx_by_call_id:
                    cmd_idx = cmd_idx_by_call_id[call_id]
                elif not call_id and pending_cmd_indices:
                    cmd_idx = pending_cmd_indices.popleft()

                if cmd_idx is not None:
                    if exit_code is not None:
                        verification_commands[cmd_idx]["exit_code"] = exit_code
                    elif status in ERROR_STATUSES or item.get("is_error") is True:
                        verification_commands[cmd_idx]["exit_code"] = 1
                    summary = _extract_output_summary(
                        verification_commands[cmd_idx]["command"], out_text, path
                    )
                    if summary:
                        verification_commands[cmd_idx]["output_summary"] = summary
                    merge_conflicts += len(CONFLICT_LINE_RE.findall(out_text))

                norm_entry = norm_calls_by_id.get(call_id)
                if norm_entry is not None:
                    body_no_preamble = TIMESTAMP_PREAMBLE_RE.sub("", out_text.lstrip())
                    if norm_entry["name"] in READ_ONLY_TOOLS and READ_FILE_BODY_RE.match(body_no_preamble):
                        continue
                    is_denial = status in DENIAL_STATUSES or bool(DENIAL_RE.search(body_no_preamble))
                    is_err = (
                        status in ERROR_STATUSES
                        or item.get("is_error") is True
                        or (exit_code is not None and exit_code != 0)
                        or body_no_preamble.lstrip().startswith("Script failed")
                        or bool(NONZERO_EXIT_RE.search(body_no_preamble))
                    )
                    if is_denial and not norm_entry["is_denial"]:
                        norm_entry["status"] = "DENIED"
                        norm_entry["is_denial"] = True
                        permission_denials += 1
                    elif is_err and not norm_entry["is_error"]:
                        norm_entry["status"] = "ERROR"
                        norm_entry["is_error"] = True
                        tool_errors += 1
                continue

        session_turns = max(assistant_messages, token_turns)
        if session_turns == 0 and norm_tool_calls:
            session_turns = 1
        planner_turns += session_turns
        session_ids.append(session_id)
        sessions.append(
            NormalizedSession(
                harness="codex",
                session_id=session_id,
                project_slug="benchmark",
                cwd=cwd,
                started_at=started_at,
                user_messages=user_messages,
                tool_calls=norm_tool_calls,
                aborted_turns=aborted_turns,
                audit_invocations=audit_invocations,
                tool_errors=tool_errors,
                permission_denials=permission_denials,
                malformed_lines=mal,
                truncated=False,
            )
        )

    if not final_summary and fallback_agent_msg:
        final_summary = fallback_agent_msg

    wall_clock_seconds = 0.0
    if earliest_dt is not None and latest_dt is not None and latest_dt >= earliest_dt:
        wall_clock_seconds = round((latest_dt - earliest_dt).total_seconds(), 3)

    return {
        "included_transcripts": [str(p) for p, _, _, _ in included_sets],
        "session_ids": session_ids,
        "sessions": sessions,
        "root_truncated": root_truncated,
        "root_filtered_records": filtered_root if root_truncated else [],
        "root_user_input_zero": root_user_input_zero,
        "conversation_count": len(included_sets),
        "wall_clock_seconds": wall_clock_seconds,
        "planner_turns": planner_turns,
        "tool_calls_total": tool_calls_total,
        "tool_calls_by_name": dict(sorted(tool_calls_by_name.items())),
        "malformed_lines": malformed_total,
        "tokens_total": tokens_total,
        "tokens_by_model": dict(sorted(tokens_by_model.items())),
        "natural_activations": activations,
        "audit_rounds_detected": audit_rounds,
        "merge_conflicts_detected": merge_conflicts,
        "final_summary": final_summary,
        "verification_commands": verification_commands,
    }


def _aggregate_health_from_sessions(sessions: Sequence[NormalizedSession]) -> dict[str, int]:
    totals = {
        "tool_errors": 0,
        "permission_denials": 0,
        "retry_loops": 0,
        "user_corrections": 0,
        "stalled_runs": 0,
    }
    for sess in sessions:
        sig = extract_session_signals(sess)
        totals["tool_errors"] += int(sig["tool_errors"])
        totals["permission_denials"] += int(sig["permission_denials"])
        totals["retry_loops"] += int(sig["retry_loops"])
        totals["user_corrections"] += int(sig["corrections"])
        totals["stalled_runs"] += int(sig["stalls"])
    return totals


def _compute_antigravity_health(transcript_paths: Sequence[Path]) -> dict[str, int | None]:
    if not transcript_paths:
        return {
            "tool_errors": None,
            "permission_denials": None,
            "retry_loops": None,
            "user_corrections": None,
            "stalled_runs": None,
        }
    sessions: list[NormalizedSession] = []
    for p in transcript_paths:
        cid = _infer_conv_id(p)
        sess, err = _scan_antigravity_transcript(
            scope_root=p.parent,
            rel_parts=(p.name,),
            session_id=cid,
            project_slug="benchmark",
            cwd="",
            started_at="",
        )
        if err is None and sess is not None:
            sessions.append(sess)
    return dict(_aggregate_health_from_sessions(sessions))


def _parse_test_counts(stdout: str, stderr: str, exit_code: int) -> dict[str, int | None]:
    combined = f"{stdout}\n{stderr}"
    m_ran = UNITTEST_RAN_RE.search(combined)
    if m_ran:
        total = int(m_ran.group(1))
        fails = sum(int(x) for x in UNITTEST_FAIL_RE.findall(combined))
        errs = sum(int(x) for x in UNITTEST_ERR_RE.findall(combined))
        failed = fails + errs
        if failed == 0 and exit_code != 0:
            return {"total_count": total, "passed_count": None, "failed_count": None}
        return {
            "total_count": total,
            "passed_count": max(0, total - failed),
            "failed_count": failed,
        }

    p_pass = sum(int(x) for x in PYTEST_PASSED_RE.findall(combined))
    p_fail = sum(int(x) for x in PYTEST_FAILED_RE.findall(combined))
    p_err = sum(int(x) for x in PYTEST_ERROR_RE.findall(combined))
    if p_pass or p_fail or p_err:
        total = p_pass + p_fail + p_err
        return {
            "total_count": total,
            "passed_count": p_pass,
            "failed_count": p_fail + p_err,
        }
    return {"total_count": None, "passed_count": None, "failed_count": None}


def _git_run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _git_require_commit(repo: Path, ref: str) -> str:
    proc = _git_run(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"Invalid git commit ref {ref!r} in {repo}: {proc.stderr.strip()}")
    return proc.stdout.strip()


_BUILD_ARTIFACT_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", "target"})
_BUILD_ARTIFACT_EXTS = frozenset({".pyc", ".pyo"})


def _is_build_artifact_rel(rel: str) -> bool:
    parts = Path(rel).parts
    if any(part in _BUILD_ARTIFACT_DIRS for part in parts):
        return True
    return Path(rel).suffix.lower() in _BUILD_ARTIFACT_EXTS


def _collect_git_stats(repo: Path, base_ref: str, trunk_ref: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    base_sha = _git_require_commit(repo, base_ref)
    head_sha = _git_require_commit(repo, "HEAD")
    trunk_sha = _git_require_commit(repo, trunk_ref)

    commits_out = _git_run(repo, "rev-list", "--count", f"{base_sha}..{head_sha}").stdout.strip()
    merges_out = _git_run(repo, "rev-list", "--merges", "--count", f"{base_sha}..{head_sha}").stdout.strip()

    # Check if the agent left uncommitted / untracked source changes (e.g. plugins whose policy
    # forbids `git commit` without explicit user authorization). Compute a read-only snapshot diff
    # via a throwaway GIT_INDEX_FILE so the repo's real index and HEAD stay untouched.
    status_proc = _git_run(repo, "status", "--porcelain=v1", "-z", "-uall")
    dirty_paths: list[str] = []
    if status_proc.returncode == 0 and status_proc.stdout:
        tokens = status_proc.stdout.split("\0")
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            idx += 1
            if len(tok) < 4:
                continue
            code = tok[:2]
            rel = tok[3:]
            if code[0] in ("R", "C") or code[1] in ("R", "C"):
                if idx < len(tokens):
                    idx += 1
            if rel and not _is_build_artifact_rel(rel):
                dirty_paths.append(rel)

    uncommitted_changes = len(dirty_paths) > 0
    if uncommitted_changes:
        with tempfile.TemporaryDirectory(prefix="pstack-score-idx-") as td:
            idx_env = dict(os.environ)
            idx_env["GIT_INDEX_FILE"] = str(Path(td) / "index")
            subprocess.run(["git", "-C", str(repo), "read-tree", "HEAD"], env=idx_env, check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo), "add", "-A", "--", *dirty_paths],
                env=idx_env,
                check=True,
                capture_output=True,
            )
            shortstat = subprocess.run(
                ["git", "-C", str(repo), "diff", "--cached", "--shortstat", base_sha],
                env=idx_env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            diff_patch = subprocess.run(
                ["git", "-C", str(repo), "diff", "--cached", base_sha],
                env=idx_env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
    else:
        shortstat = _git_run(repo, "diff", "--shortstat", f"{base_sha}..{head_sha}").stdout.strip()
        diff_patch = _git_run(repo, "diff", f"{base_sha}..{head_sha}").stdout

    m_files = DIFF_STAT_FILES_RE.search(shortstat)
    m_ins = DIFF_STAT_INS_RE.search(shortstat)
    m_del = DIFF_STAT_DEL_RE.search(shortstat)

    git_stats = {
        "base_sha": base_sha,
        "head_sha": head_sha,
        "commits": int(commits_out) if commits_out.isdigit() else 0,
        "merge_commits": int(merges_out) if merges_out.isdigit() else 0,
        "files_changed": int(m_files.group(1)) if m_files else 0,
        "insertions": int(m_ins.group(1)) if m_ins else 0,
        "deletions": int(m_del.group(1)) if m_del else 0,
        "uncommitted_changes": uncommitted_changes,
    }

    mt = _git_run(repo, "merge-tree", "--write-tree", "--name-only", "-z", trunk_sha, head_sha)
    if mt.returncode == 0:
        trunk_check = {
            "trunk_sha": trunk_sha,
            "clean_merge": True,
            "conflict_files": [],
        }
    elif mt.returncode == 1:
        tokens = mt.stdout.split("\0")
        conflict_files: list[str] = []
        for tok in tokens[1:]:
            if tok == "":
                break
            conflict_files.append(tok)
        trunk_check = {
            "trunk_sha": trunk_sha,
            "clean_merge": False,
            "conflict_files": sorted(set(conflict_files)),
        }
    else:
        raise RuntimeError(
            f"git merge-tree failed (exit {mt.returncode}): {mt.stderr.strip() or mt.stdout.strip()}"
        )

    return git_stats, trunk_check, diff_patch


def _expand_cmd(cmd: Sequence[str] | None, *, task_dir: Path | None, repo_path: Path) -> list[str] | None:
    if not cmd:
        return None
    mapping = {
        "repo": str(repo_path.resolve()),
        "task_dir": str(task_dir.resolve()) if task_dir is not None else "",
        "python": sys.executable,
    }
    expanded: list[str] = []
    for part in cmd:
        out = part
        for k, v in mapping.items():
            out = out.replace("{" + k + "}", v)
        expanded.append(out)
    return expanded


def _render_scorecard_md(card: dict[str, Any]) -> str:
    prov = card["provenance"]
    cost = card["cost"]
    proc = card["process"]
    checks = card["checks"]
    health = card["transcript_health"]
    tok = cost["tokens_total"]
    lines = [
        f"# Benchmark Scorecard: `{prov['task_id']}` / `{prov['run_id']}` ({prov['arm']})",
        "",
        "## Provenance",
        f"- **Arm:** `{prov['arm']}`",
        f"- **Prompt Contamination Lint:** `{'PASS' if prov['prompt_lint_passed'] else 'FAIL'}`"
        + (
            f" (violations: `{', '.join(prov['prompt_lint_violations'])}`)"
            if prov["prompt_lint_violations"]
            else ""
        ),
        f"- **Base → Head:** `{prov['base_sha'][:10]}` → `{prov['head_sha'][:10]}`",
        f"- **Conversations:** {cost['conversation_count']} (root: `{prov['conversation_id'] or 'offline'}`)",
        "",
        "## Cost & Latency",
        f"- **Wall-Clock Duration:** {cost['wall_clock_seconds']:.1f}s",
        f"- **Planner Turns / Tool Calls:** {cost['planner_turns']} / {cost['tool_calls_total']}",
        f"- **Tokens Total:** in={tok['input_tokens']:,}, cache_read={tok['cache_read_tokens']:,}, out={tok['output_tokens']:,}",
        "",
        "## Process & Natural Activations",
        f"- **Audit Rounds Detected:** {proc['audit_rounds_detected']}",
        f"- **Merge Conflicts Detected (transcript):** {proc['merge_conflicts_detected']}",
        f"- **Git Stats:** {proc['git_stats']['commits']} commits, {proc['git_stats']['files_changed']} files (+{proc['git_stats']['insertions']}/-{proc['git_stats']['deletions']})",
        f"- **Activations:** `{json.dumps(proc['natural_activations'], sort_keys=True)}`",
        f"- **Transcript Health:** errors={health.get('tool_errors')}, denials={health.get('permission_denials')}, loops={health.get('retry_loops')}, stalls={health.get('stalled_runs')}",
        "",
        "## Automated Correctness Checks",
        f"- **Repo Tests (Hermetic):** `{checks['repo_tests_hermetic']['passed'] if checks['repo_tests_hermetic'] else 'skipped'}`",
        f"- **Holdout Tests (Hidden):** `{checks['holdout_tests']['passed'] if checks['holdout_tests'] else 'skipped'}`"
        + (
            f" ({checks['holdout_tests']['passed_count']}/{checks['holdout_tests']['total_count']})"
            if checks["holdout_tests"] and checks["holdout_tests"].get("total_count") is not None
            else ""
        ),
        f"- **Trunk Merge Clean:** `{checks['trunk_merge_clean']['clean_merge']}`",
        "",
    ]
    return "\n".join(lines)


def score_run(
    *,
    arm: str,
    run_id: str,
    repo_path: Path,
    base_ref: str,
    out_dir: Path,
    task_dir: Path | None = None,
    task_id: str | None = None,
    prompt_file: Path | None = None,
    test_cmd: Sequence[str] | None = None,
    holdout_cmd: Sequence[str] | None = None,
    trunk_ref: str | None = None,
    conversation_id: str | None = None,
    transcript_paths: Sequence[Path] | None = None,
    offline_brain_dir: Path | None = None,
    codex_home_dir: Path | None = None,
    codex_sessions_dir: Path | None = None,
    arm_manifest_path: Path | None = None,
    app_data_dir: Path | None = None,
    first_turn_only: bool = True,
    offline: bool = False,
) -> dict[str, Any]:
    """Run all automated metrics and write scorecard + blind-review artifacts into out_dir."""
    task_cfg: dict[str, Any] = {}
    if task_dir is not None:
        if not task_dir.is_dir():
            raise FileNotFoundError(f"Task directory does not exist: {task_dir}")
        task_json = task_dir / "task.json"
        if not task_json.is_file():
            raise FileNotFoundError(f"Missing task.json in task directory: {task_dir}")
        task_cfg = json.loads(task_json.read_text(encoding="utf-8"))
        if prompt_file is None and (task_dir / "prompt.md").is_file():
            prompt_file = task_dir / "prompt.md"

    resolved_task_id = task_id or task_cfg.get("task_id") or (task_dir.name if task_dir else "unnamed")
    resolved_test_cmd = _expand_cmd(test_cmd or task_cfg.get("test_cmd"), task_dir=task_dir, repo_path=repo_path)
    resolved_holdout_cmd = _expand_cmd(
        holdout_cmd or task_cfg.get("holdout_cmd"), task_dir=task_dir, repo_path=repo_path
    )

    prompt_violations_set: set[str] = set()
    if prompt_file is not None and prompt_file.is_file():
        prompt_violations_set.update(lint_prompt(prompt_file.read_text(encoding="utf-8")))

    arm_manifest: dict[str, Any] | None = None
    if arm_manifest_path is not None and arm_manifest_path.is_file():
        arm_manifest = json.loads(arm_manifest_path.read_text(encoding="utf-8"))

    discovered_ids: list[str] = []
    resolved_transcripts: list[Path] = []
    root_tx: Path | None = None
    is_codex_mode = False
    codex_source_dir = codex_home_dir if codex_home_dir is not None else codex_sessions_dir

    if transcript_paths:
        resolved_transcripts = [Path(p) for p in transcript_paths]
        root_tx = resolved_transcripts[0]
        is_codex_mode = _is_codex_rollout_file(root_tx)
    elif codex_source_dir is not None:
        is_codex_mode = True
        resolved_transcripts = discover_codex_rollout_files(codex_source_dir)
        if resolved_transcripts:
            root_tx = resolved_transcripts[0]
    elif offline_brain_dir is not None:
        brain_root = Path(offline_brain_dir)
        if brain_root.is_symlink() or not brain_root.is_dir():
            raise ValueError(f"Invalid or symlinked offline_brain_dir: {brain_root}")
        by_cid: dict[str, Path] = {}
        for child in sorted(brain_root.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            tx = child / ".system_generated" / "logs" / "transcript.jsonl"
            if tx.is_file() and not tx.is_symlink():
                by_cid[child.name] = tx
        ordered_cids: list[str] = []
        if conversation_id and conversation_id in by_cid:
            ordered_cids.append(conversation_id)
        for cid in sorted(by_cid.keys()):
            if cid not in ordered_cids:
                ordered_cids.append(cid)
        discovered_ids = ordered_cids
        resolved_transcripts = [by_cid[cid] for cid in ordered_cids]
        if resolved_transcripts:
            root_tx = resolved_transcripts[0]
    elif conversation_id and not offline:
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        if not ls_addr or not csrf:
            raise RuntimeError(
                "ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are required with --conversation-id"
            )
        tree = discover_conversation_tree(conversation_id, ls_addr, csrf)
        discovered_ids = [entry["id"] for entry in tree]
        base_app = app_data_dir or Path(
            os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or (Path.home() / ".gemini" / "antigravity")
        )
        for cid in discovered_ids:
            tx_path = base_app / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            if tx_path.is_file():
                resolved_transcripts.append(tx_path)
        if resolved_transcripts:
            root_tx = resolved_transcripts[0]

    if is_codex_mode:
        tx_metrics = parse_codex_rollout_metrics(
            resolved_transcripts, root_path=root_tx, first_turn_only=first_turn_only
        )
        if not discovered_ids and tx_metrics["session_ids"]:
            discovered_ids = list(tx_metrics["session_ids"])
        if not conversation_id and discovered_ids:
            conversation_id = discovered_ids[0]
        if tx_metrics["sessions"]:
            health: dict[str, Any] = dict(_aggregate_health_from_sessions(tx_metrics["sessions"]))
        else:
            health = {
                "tool_errors": None,
                "permission_denials": None,
                "retry_loops": None,
                "user_corrections": None,
                "stalled_runs": None,
            }
    else:
        tx_metrics = parse_transcript_metrics(
            resolved_transcripts, root_path=root_tx, first_turn_only=first_turn_only
        )
        included_paths = [Path(p) for p in tx_metrics["included_transcripts"]]
        health = _compute_antigravity_health(included_paths)

    if tx_metrics["root_user_input_zero"]:
        prompt_violations_set.update(lint_prompt(tx_metrics["root_user_input_zero"]))
    prompt_violations = sorted(prompt_violations_set)

    final_summary = tx_metrics["final_summary"]
    if not final_summary:
        codex_last = out_dir / "codex_last_message.md"
        if codex_last.is_file() and not codex_last.is_symlink():
            final_summary = codex_last.read_text(encoding="utf-8", errors="replace").strip()

    git_stats, trunk_check, diff_patch = _collect_git_stats(
        repo_path, base_ref=base_ref, trunk_ref=trunk_ref or base_ref
    )

    repo_test_result: dict[str, Any] | None = None
    if resolved_test_cmd:
        raw_res = run_hermetic_command(resolved_test_cmd, cwd=repo_path)
        counts = _parse_test_counts(raw_res["stdout"], raw_res["stderr"], raw_res["exit_code"])
        repo_test_result = {
            "cmd": raw_res["cmd"],
            "exit_code": raw_res["exit_code"],
            "duration_s": raw_res["duration_s"],
            "passed": raw_res["passed"],
            "timed_out": raw_res["timed_out"],
            **counts,
        }

    holdout_result: dict[str, Any] | None = None
    if resolved_holdout_cmd:
        raw_h = run_hermetic_command(resolved_holdout_cmd, cwd=repo_path)
        h_counts = _parse_test_counts(raw_h["stdout"], raw_h["stderr"], raw_h["exit_code"])
        holdout_result = {
            "cmd": raw_h["cmd"],
            "exit_code": raw_h["exit_code"],
            "duration_s": raw_h["duration_s"],
            "passed": raw_h["passed"],
            "timed_out": raw_h["timed_out"],
            **h_counts,
        }

    scorecard: dict[str, Any] = {
        "schema_version": 1,
        "scored_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "provenance": {
            "task_id": resolved_task_id,
            "arm": arm,
            "run_id": run_id,
            "repo_path": str(repo_path.resolve()),
            "base_sha": git_stats["base_sha"],
            "head_sha": git_stats["head_sha"],
            "conversation_id": conversation_id,
            "child_conversation_ids": discovered_ids[1:] if len(discovered_ids) > 1 else [],
            "first_turn_only": first_turn_only,
            "prompt_lint_passed": len(prompt_violations) == 0,
            "prompt_lint_violations": prompt_violations,
            "arm_manifest": arm_manifest,
        },
        "cost": {
            "wall_clock_seconds": tx_metrics["wall_clock_seconds"],
            "conversation_count": tx_metrics["conversation_count"],
            "planner_turns": tx_metrics["planner_turns"],
            "tool_calls_total": tx_metrics["tool_calls_total"],
            "tool_calls_by_name": tx_metrics["tool_calls_by_name"],
            "tokens_total": tx_metrics["tokens_total"],
            "tokens_by_model": tx_metrics["tokens_by_model"],
        },
        "process": {
            "natural_activations": tx_metrics["natural_activations"],
            "audit_rounds_detected": tx_metrics["audit_rounds_detected"],
            "merge_conflicts_detected": tx_metrics["merge_conflicts_detected"],
            "malformed_transcript_lines": tx_metrics["malformed_lines"],
            "git_stats": git_stats,
        },
        "transcript_health": health,
        "checks": {
            "repo_tests_hermetic": repo_test_result,
            "holdout_tests": holdout_result,
            "trunk_merge_clean": trunk_check,
        },
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "scorecard.json").write_text(
        json.dumps(scorecard, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "scorecard.md").write_text(_render_scorecard_md(scorecard), encoding="utf-8")
    (out_dir / "git_diff.patch").write_text(diff_patch, encoding="utf-8")
    (out_dir / "final_summary.md").write_text(final_summary + "\n", encoding="utf-8")

    cmd_lines: list[str] = []
    for entry in tx_metrics["verification_commands"]:
        cmd_lines.append(f"[{entry['transcript']}] exit={entry['exit_code']} :: {entry['command']}")
        for out_line in entry.get("output_summary") or []:
            cmd_lines.append(f"  | {out_line}")
    (out_dir / "verification_commands.txt").write_text(
        ("\n".join(cmd_lines) + "\n") if cmd_lines else "_No command entries recorded._\n",
        encoding="utf-8",
    )
    return scorecard


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score one completed benchmark run.")
    parser.add_argument("--task-dir", type=Path, default=None, help="Task directory containing task.json & prompt.md.")
    parser.add_argument("--task-id", default=None)
    parser.add_argument("--prompt-file", type=Path, default=None)
    parser.add_argument("--test-cmd", default=None, help="Shell-quoted test command override.")
    parser.add_argument("--holdout-cmd", default=None, help="Shell-quoted holdout command override.")
    parser.add_argument("--arm", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--trunk-ref", default=None)
    parser.add_argument("--conversation-id", default=None)
    parser.add_argument("--transcript", type=Path, action="append", default=None)
    parser.add_argument(
        "--offline-brain-dir",
        type=Path,
        default=None,
        help="Isolated per-container brain/ directory containing Antigravity transcripts.",
    )
    parser.add_argument(
        "--codex-home-dir",
        "--codex-sessions-dir",
        dest="codex_home_dir",
        type=Path,
        default=None,
        help="Isolated Codex home or codex_sessions/ directory containing rollout-*.jsonl logs.",
    )
    parser.add_argument("--arm-manifest", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--all-turns", action="store_true", help="Include follow-up turns after initial prompt.")
    parser.add_argument("--offline", action="store_true", help="Never query host ConversationService.")
    args = parser.parse_args(argv)

    card = score_run(
        arm=args.arm,
        run_id=args.run_id,
        repo_path=args.repo,
        base_ref=args.base_ref,
        trunk_ref=args.trunk_ref,
        out_dir=args.out_dir,
        task_dir=args.task_dir,
        task_id=args.task_id,
        prompt_file=args.prompt_file,
        test_cmd=shlex.split(args.test_cmd) if args.test_cmd else None,
        holdout_cmd=shlex.split(args.holdout_cmd) if args.holdout_cmd else None,
        conversation_id=args.conversation_id,
        transcript_paths=args.transcript,
        offline_brain_dir=args.offline_brain_dir,
        codex_home_dir=args.codex_home_dir,
        arm_manifest_path=args.arm_manifest,
        first_turn_only=not args.all_turns,
        offline=args.offline,
    )
    print(json.dumps(card, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
