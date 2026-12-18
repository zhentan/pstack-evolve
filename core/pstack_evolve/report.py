"""Decision logging, failure-to-eval case scaffolder, and 3-layer weekly progress reporter."""

from __future__ import annotations

import csv
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .adapters._common import open_contained_binary, read_existing_text_nofollow, resolve_home
from .adapters.codex import resolve_codex_home
from .pointer import (
    MARKER_BEGIN,
    MARKER_END,
    POINTER_MAX_BYTES,
    atomic_write_text,
    ensure_dir_nofollow,
    reject_symlink_chain,
)
from .redact import redact_secrets
from .signals import append_jsonl_nofollow, normalize_utc

VALID_ACTIONS = frozenset({"approve", "reject", "benchmark", "prune"})
VALID_CATEGORIES = frozenset(
    {"MEMORY_FACT", "TASTE_RULE", "SKILL_PATCH", "NEW_SKILL", "PRUNE_CANDIDATE"}
)
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HARNESS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CORE_MEMORY_FILES = ("README.md", "me.md", "voice.md", "facts.md", "decisions.md", "taste.md")
MEMORY_FILE_LINE_CAP = 80
MARKED_POINTER_FILENAMES = frozenset({"AGENTS.md", "CLAUDE.md"})


def _validate_slug(value: str, label: str) -> str:
    val = value.strip()
    if (
        not val
        or ".." in val
        or "/" in val
        or "\\" in val
        or "\x00" in val
        or not SLUG_RE.fullmatch(val)
    ):
        raise ValueError(
            f"invalid {label} slug {value!r} (expected safe [A-Za-z0-9._-] without traversal)"
        )
    return val


def _read_jsonl_nofollow(path: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    malformed = 0
    raw = read_existing_text_nofollow(path)
    if raw is None:
        return rows, malformed
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        else:
            malformed += 1
    return rows, malformed


def _parse_date(val: Any) -> datetime | None:
    if not isinstance(val, str) or len(val) < 10:
        return None
    try:
        return datetime.strptime(val[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _safe_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return int(val)
    except (ValueError, TypeError):
        return 0


def record_decision(
    *,
    memory_dir: Path,
    proposal_id: str,
    action: str,
    target: str,
    reason: str,
    harness: str = "shared",
    category: str = "",
    date: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Append one secret-redacted triage decision to <memory_dir>/metrics/decisions.jsonl."""
    mem_abs = reject_symlink_chain(memory_dir)
    ref_now = normalize_utc(now_utc)

    date_str = date.strip() if date is not None else ref_now.strftime("%Y-%m-%d")
    if not DATE_RE.fullmatch(date_str):
        raise ValueError(f"invalid date {date_str!r} (expected YYYY-MM-DD)")

    pid = proposal_id.strip()
    if not pid or len(pid) > 64 or any(ch in pid for ch in ("\n", "\r", "\x00")):
        raise ValueError(f"invalid proposal_id: {proposal_id!r}")

    act = action.strip().lower()
    if act not in VALID_ACTIONS:
        raise ValueError(f"invalid action {action!r}; expected one of {sorted(VALID_ACTIONS)}")

    tgt = redact_secrets(" ".join(target.split()))[:200]
    if not tgt:
        raise ValueError("target must be non-empty")

    har = harness.strip().lower()
    if not HARNESS_RE.fullmatch(har) or ".." in har:
        raise ValueError(f"invalid harness {harness!r}")

    cat = category.strip().upper()
    if cat and cat not in VALID_CATEGORIES:
        raise ValueError(f"invalid category {category!r}; expected one of {sorted(VALID_CATEGORIES)}")

    clean_reason = redact_secrets(" ".join(reason.split()))[:200]
    row: dict[str, Any] = {
        "ts": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date": date_str,
        "proposal_id": pid,
        "action": act,
        "target": tgt,
        "harness": har,
        "reason": clean_reason,
    }
    if cat:
        row["category"] = cat

    log_path = mem_abs / "metrics" / "decisions.jsonl"
    append_jsonl_nofollow(log_path, row)
    return row


def add_eval_case(
    *,
    memory_dir: Path,
    slug: str,
    source_session: str,
    failure_summary: str,
    expected_behavior: str,
    force: bool = False,
    now_utc: datetime | None = None,
) -> Path:
    """Scaffold a redacted failure-to-eval case at <memory_dir>/evals/cases/<slug>.md (0600 perms)."""
    mem_abs = reject_symlink_chain(memory_dir)
    safe_slug = _validate_slug(slug, "eval case")
    if not failure_summary.strip():
        raise ValueError("failure_summary must be non-empty")
    if not expected_behavior.strip():
        raise ValueError("expected_behavior must be non-empty")

    evals_dir = ensure_dir_nofollow(mem_abs / "evals", mode=0o700)
    cases_dir = ensure_dir_nofollow(evals_dir / "cases", mode=0o700)
    case_path = cases_dir / f"{safe_slug}.md"

    if os.path.abspath(case_path.parent) != os.path.abspath(cases_dir):
        raise ValueError(f"eval case path escapes evals/cases: {case_path}")
    if case_path.is_symlink():
        raise ValueError(f"refusing symlink eval case target: {case_path}")
    if case_path.exists() and not force:
        raise FileExistsError(f"eval case already exists: {case_path}")

    ref_now = normalize_utc(now_utc)
    clean_source = redact_secrets(" ".join(source_session.split())) if source_session.strip() else "manual"
    clean_failure = redact_secrets(failure_summary.strip())
    clean_expected = redact_secrets(expected_behavior.strip())

    content = (
        f"# Eval Case: {safe_slug}\n\n"
        f"- **Created:** {ref_now.strftime('%Y-%m-%d')}\n"
        f"- **Source Session:** {clean_source}\n\n"
        f"## Failure Summary\n\n{clean_failure}\n\n"
        f"## Expected Behavior\n\n{clean_expected}\n"
    )
    atomic_write_text(case_path, content, mode=0o600)
    return case_path


def _window_friction(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    convs = sum(_safe_int(r.get("conversations_scanned", 0)) for r in rows)
    corr = sum(_safe_int(r.get("corrections", 0)) for r in rows)
    retries = sum(_safe_int(r.get("retry_loops", 0)) for r in rows)
    spikes = sum(_safe_int(r.get("audit_spikes", 0)) for r in rows)
    errors = sum(_safe_int(r.get("tool_errors", 0)) for r in rows)
    denials = sum(_safe_int(r.get("permission_denials", 0)) for r in rows)
    stalls = sum(_safe_int(r.get("stalls", 0)) for r in rows)
    friction_total = corr + retries + spikes
    rate = (friction_total / convs) if convs > 0 else None
    return {
        "days": len({str(r.get("date", ""))[:10] for r in rows if r.get("date")}),
        "conversations": convs,
        "corrections": corr,
        "retry_loops": retries,
        "tool_errors": errors,
        "permission_denials": denials,
        "stalls": stalls,
        "audit_spikes": spikes,
        "friction_per_conv": round(rate, 3) if rate is not None else None,
    }


def _default_pointer_paths(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[Path]:
    home_dir = resolve_home(home, env)
    candidates: list[Path] = [
        home_dir / ".gemini" / "config" / "rules" / "pstack-memory.md",
    ]
    resolved_codex, _ = resolve_codex_home(env=env, home=home_dir)
    candidates.append((resolved_codex or (home_dir / ".codex")) / "AGENTS.md")
    candidates.append(home_dir / ".claude" / "CLAUDE.md")

    deduped: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        norm = os.path.abspath(os.path.expanduser(path))
        if norm not in seen:
            seen.add(norm)
            deduped.append(Path(norm))
    return deduped


def _inspect_single_pointer(path: Path, bloat_violations: list[str]) -> dict[str, Any]:
    norm = Path(os.path.abspath(os.path.expanduser(path)))
    is_marked_name = norm.name in MARKED_POINTER_FILENAMES
    default_kind = "marked" if is_marked_name else "standalone"

    try:
        reject_symlink_chain(norm)
    except ValueError as exc:
        bloat_violations.append(f"pointer {norm}: {exc}")
        return {
            "path": str(norm),
            "kind": default_kind,
            "exists": True,
            "bytes": None,
            "max_bytes": POINTER_MAX_BYTES,
            "within_cap": False,
            "error": str(exc),
        }

    if not norm.parent.exists():
        return {
            "path": str(norm),
            "kind": default_kind,
            "exists": False,
            "bytes": None,
            "max_bytes": POINTER_MAX_BYTES,
            "within_cap": True,
            "error": None,
        }

    fh, err = open_contained_binary(norm.parent, (norm.name,))
    if err == "missing":
        return {
            "path": str(norm),
            "kind": default_kind,
            "exists": False,
            "bytes": None,
            "max_bytes": POINTER_MAX_BYTES,
            "within_cap": True,
            "error": None,
        }
    if err is not None or fh is None:
        bloat_violations.append(f"pointer {norm}: unreadable ({err})")
        return {
            "path": str(norm),
            "kind": default_kind,
            "exists": True,
            "bytes": None,
            "max_bytes": POINTER_MAX_BYTES,
            "within_cap": False,
            "error": err or "unreadable",
        }

    try:
        with fh:
            raw = fh.read()
    except OSError as exc:
        bloat_violations.append(f"pointer {norm}: read error ({exc})")
        return {
            "path": str(norm),
            "kind": default_kind,
            "exists": True,
            "bytes": None,
            "max_bytes": POINTER_MAX_BYTES,
            "within_cap": False,
            "error": str(exc),
        }

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        bloat_violations.append(f"pointer {norm}: invalid UTF-8")
        return {
            "path": str(norm),
            "kind": default_kind,
            "exists": True,
            "bytes": len(raw),
            "max_bytes": POINTER_MAX_BYTES,
            "within_cap": False,
            "error": "invalid_utf8",
        }

    has_begin = MARKER_BEGIN in text
    has_end = MARKER_END in text
    if has_begin or has_end or is_marked_name:
        if not has_begin and not has_end:
            return {
                "path": str(norm),
                "kind": "marked",
                "exists": True,
                "bytes": 0,
                "max_bytes": POINTER_MAX_BYTES,
                "within_cap": True,
                "error": None,
            }
        begin_count = text.count(MARKER_BEGIN)
        end_count = text.count(MARKER_END)
        if begin_count != 1 or end_count != 1 or text.index(MARKER_END) < text.index(MARKER_BEGIN):
            bloat_violations.append(f"pointer {norm}: malformed memory marker block")
            return {
                "path": str(norm),
                "kind": "marked",
                "exists": True,
                "bytes": None,
                "max_bytes": POINTER_MAX_BYTES,
                "within_cap": False,
                "error": "malformed_markers",
            }
        begin_idx = text.index(MARKER_BEGIN)
        end_idx = text.index(MARKER_END)
        block = text[begin_idx : end_idx + len(MARKER_END)]
        block_bytes = len(block.encode("utf-8"))
        within = block_bytes <= POINTER_MAX_BYTES
        if not within:
            bloat_violations.append(
                f"pointer marker block in {norm}: {block_bytes} B (> {POINTER_MAX_BYTES} B)"
            )
        return {
            "path": str(norm),
            "kind": "marked",
            "exists": True,
            "bytes": block_bytes,
            "max_bytes": POINTER_MAX_BYTES,
            "within_cap": within,
            "error": None,
        }

    file_bytes = len(raw)
    within = file_bytes <= POINTER_MAX_BYTES
    if not within:
        bloat_violations.append(
            f"pointer rule {norm}: {file_bytes} B (> {POINTER_MAX_BYTES} B)"
        )
    return {
        "path": str(norm),
        "kind": "standalone",
        "exists": True,
        "bytes": file_bytes,
        "max_bytes": POINTER_MAX_BYTES,
        "within_cap": within,
        "error": None,
    }


def _inspect_memory_hygiene(
    memory_dir: Path,
    pointer_paths: Sequence[Path],
) -> dict[str, Any]:
    file_lines: dict[str, int] = {}
    bloat_violations: list[str] = []

    def _check_md(rel_label: str, path: Path) -> None:
        try:
            text = read_existing_text_nofollow(path)
        except ValueError as exc:
            bloat_violations.append(f"{rel_label}: {exc}")
            return
        if text is None:
            return
        cnt = len(text.splitlines())
        file_lines[rel_label] = cnt
        if cnt > MEMORY_FILE_LINE_CAP:
            bloat_violations.append(f"{rel_label}: {cnt} lines (> {MEMORY_FILE_LINE_CAP})")

    for name in CORE_MEMORY_FILES:
        _check_md(name, memory_dir / name)

    projects_dir = memory_dir / "projects"
    if projects_dir.is_dir() and not projects_dir.is_symlink():
        for p in sorted(projects_dir.glob("*.md")):
            _check_md(f"projects/{p.name}", p)

    pointers = [_inspect_single_pointer(p, bloat_violations) for p in pointer_paths]
    rule_bytes = next((p["bytes"] for p in pointers if p["exists"] and p["bytes"] is not None), None)

    return {
        "file_lines": file_lines,
        "rule_bytes": rule_bytes,
        "pointers": pointers,
        "bloat_violations": bloat_violations,
    }


def _inspect_eval_curves(memory_dir: Path) -> tuple[list[dict[str, Any]], int]:
    curves: list[dict[str, Any]] = []
    evals_dir = memory_dir / "evals"
    if not evals_dir.is_dir() or evals_dir.is_symlink():
        return curves, 0

    cases_dir = evals_dir / "cases"
    eval_cases_count = 0
    if cases_dir.is_dir() and not cases_dir.is_symlink():
        eval_cases_count = sum(
            1
            for entry in cases_dir.iterdir()
            if not entry.is_symlink() and (entry.is_file() or entry.is_dir())
        )

    for sdir in sorted(evals_dir.iterdir()):
        if sdir.name in ("cases", "holdout_cases") or not sdir.is_dir() or sdir.is_symlink():
            continue
        tsv = sdir / "eval_log.tsv"
        try:
            tsv_text = read_existing_text_nofollow(tsv)
        except ValueError:
            continue
        if tsv_text is None:
            continue
        rows = list(csv.DictReader(io.StringIO(tsv_text), delimiter="\t"))
        if not rows:
            continue

        baseline_dev: float | None = None
        current_dev: float | None = None
        net_bytes = 0
        kept_iters = 0
        reverted_iters = 0
        overfit_warning = False
        holdout_note = ""
        holdout_delta: float | None = None

        for r in rows:
            dec = str(r.get("decision") or "").upper()
            it = str(r.get("iter") or "").lower()
            try:
                rate = (
                    float(r.get("dev_pass_rate"))
                    if r.get("dev_pass_rate") not in (None, "", "-")
                    else None
                )
            except ValueError:
                rate = None
            try:
                bdelta = (
                    int(r.get("bytes_delta"))
                    if r.get("bytes_delta") not in (None, "", "-")
                    else 0
                )
            except ValueError:
                bdelta = 0

            if it == "holdout" or "OVERFIT" in dec or dec.startswith("HOLDOUT"):
                if "OVERFIT" in dec:
                    overfit_warning = True
                holdout_note = str(r.get("reason") or dec)
                m = re.search(r"([0-9.]+)\s*->\s*([0-9.]+)", holdout_note)
                if m:
                    holdout_delta = round(float(m.group(2)) - float(m.group(1)), 4)
                continue

            if dec == "BASELINE":
                baseline_dev = rate
                current_dev = rate
                overfit_warning = False
                holdout_note = ""
                holdout_delta = None
            elif dec.startswith("KEEP"):
                kept_iters += 1
                current_dev = rate if rate is not None else current_dev
                net_bytes += bdelta
            elif dec.startswith("REVERT"):
                reverted_iters += 1

        curves.append(
            {
                "skill": sdir.name,
                "baseline_dev": baseline_dev,
                "current_dev": current_dev,
                "kept_iters": kept_iters,
                "reverted_iters": reverted_iters,
                "net_bytes": net_bytes,
                "overfit_warning": overfit_warning,
                "holdout_delta": holdout_delta,
                "holdout_note": holdout_note,
            }
        )
    return curves, eval_cases_count


def _dedupe_telemetry_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        dt = _parse_date(row.get("date") or row.get("ts"))
        if dt is None:
            continue
        date_key = dt.strftime("%Y-%m-%d")
        harness_key = str(row.get("harness") or "shared").strip().lower() or "shared"
        item = dict(row)
        item["date"] = date_key
        item["harness"] = harness_key
        deduped[(date_key, harness_key)] = item
    return [deduped[k] for k in sorted(deduped.keys())]


def _render_report_markdown(
    *,
    week_id: str,
    verdict: str,
    generated_at: str,
    window_days: int,
    recent_stats: Mapping[str, Any],
    prior_stats: Mapping[str, Any],
    by_harness_stats: Mapping[str, Mapping[str, Any]],
    friction_delta_pct: float | None,
    total_dec: int,
    acceptance_pct: float | None,
    prune_pct: float | None,
    hygiene: Mapping[str, Any],
    eval_cases_count: int,
    eval_curves: Sequence[Mapping[str, Any]],
    benchmark_summaries: Sequence[str],
) -> str:
    delta_str = f"{friction_delta_pct:+.1f}%" if friction_delta_pct is not None else "n/a"
    acc_str = f"{acceptance_pct:.1f}%" if acceptance_pct is not None else "n/a"
    prune_str = f"{prune_pct:.1f}%" if prune_pct is not None else "n/a"
    bloat_str = (
        ", ".join(hygiene["bloat_violations"]) if hygiene["bloat_violations"] else "0 (clean)"
    )

    lines = [
        f"# `pstack-evolve` Progress Report — {week_id}",
        "",
        f"**Verdict:** `{verdict}` *(generated {generated_at})*",
        "",
        "## Layer A — Real-World Session Friction & Memory Hygiene",
        f"- **Recent {window_days}d:** {recent_stats['conversations']} convs, "
        f"{recent_stats['corrections']} corrections, "
        f"{recent_stats['retry_loops']} retry loops, "
        f"{recent_stats['audit_spikes']} audit spikes "
        f"(friction/conv: `{recent_stats['friction_per_conv'] if recent_stats['friction_per_conv'] is not None else 'n/a'}`)",
        f"- **Prior {window_days}d:** {prior_stats['conversations']} convs, "
        f"{prior_stats['corrections']} corrections, "
        f"{prior_stats['retry_loops']} retry loops, "
        f"{prior_stats['audit_spikes']} audit spikes "
        f"(friction/conv: `{prior_stats['friction_per_conv'] if prior_stats['friction_per_conv'] is not None else 'n/a'}`)",
        f"- **Friction Delta:** `{delta_str}`",
        f"- **Dreaming Decisions:** {total_dec} total (acceptance: `{acc_str}`, prune ratio: `{prune_str}`)",
    ]
    if by_harness_stats:
        harness_summary = "; ".join(
            f"{h} ({st['conversations']} convs, {st['corrections']} corr, {st['retry_loops']} retry)"
            for h, st in by_harness_stats.items()
        )
        lines.append(f"- **By Harness (Recent {window_days}d):** {harness_summary}")

    if hygiene["pointers"]:
        lines.append("- **Pointer Byte Caps (`<= 500 B`):**")
        for ptr in hygiene["pointers"]:
            if not ptr["exists"]:
                status_txt = "absent"
            elif ptr["bytes"] is None:
                status_txt = f"error ({ptr['error']})"
            else:
                cap_state = "ok" if ptr["within_cap"] else "EXCEEDED"
                status_txt = f"{ptr['bytes']} B / {POINTER_MAX_BYTES} B ({ptr['kind']}, {cap_state})"
            lines.append(f"  - `{ptr['path']}`: {status_txt}")
    else:
        lines.append("- **Pointer Byte Caps:** not checked")

    lines.extend(
        [
            f"- **Bloat Violations (`>{MEMORY_FILE_LINE_CAP}` lines or `>{POINTER_MAX_BYTES} B`):** {bloat_str}",
            "",
            "## Layer B — Eval-Gated Skill Evolution (`eval_log.tsv`)",
            f"- **Captured Eval Cases (`evals/cases/`):** {eval_cases_count}",
        ]
    )
    if not eval_curves:
        lines.append("- _No skill evolution runs recorded yet._")
    else:
        lines.append(
            "| Skill | Baseline Dev | Current Dev | Kept / Reverted | Net Bytes | Holdout / Status |"
        )
        lines.append("|---|---:|---:|---:|---:|---|")
        for c in eval_curves:
            b_str = f"{c['baseline_dev']:.3f}" if c["baseline_dev"] is not None else "-"
            cur_str = f"{c['current_dev']:.3f}" if c["current_dev"] is not None else "-"
            status = (
                "OVERFIT_WARNING: " + c["holdout_note"]
                if c["overfit_warning"]
                else (c["holdout_note"] or "ok")
            )
            lines.append(
                f"| `{c['skill']}` | {b_str} | {cur_str} | "
                f"{c['kept_iters']} / {c['reverted_iters']} | "
                f"`{c['net_bytes']:+d} B` | {status} |"
            )

    lines.extend(["", "## Layer C — Coding-Harness Benchmarks"])
    if not benchmark_summaries:
        lines.append("- _No external benchmark summaries supplied (`benchmarks_results_dir`)._")
    else:
        for p in benchmark_summaries:
            lines.append(f"- `{p}`")
    lines.append("")
    return "\n".join(lines)


def generate_weekly_report(
    *,
    memory_dir: Path,
    weeks: int = 1,
    pointer_paths: list[Path] | None = None,
    now_utc: datetime | None = None,
    benchmarks_results_dir: Path | None = None,
    write_report: bool = True,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Compile 3-layer progress report, check pointer caps & bloat, and write reports/YYYY-Www.md."""
    if weeks < 1:
        raise ValueError("weeks must be >= 1")

    mem_abs = reject_symlink_chain(memory_dir)
    ref_now = normalize_utc(now_utc)
    today = ref_now.replace(hour=0, minute=0, second=0, microsecond=0)
    window_days = weeks * 7
    recent_start = today - timedelta(days=window_days - 1)
    prior_start = today - timedelta(days=(2 * window_days) - 1)

    raw_tel_rows, tel_malformed = _read_jsonl_nofollow(
        mem_abs / "metrics" / "daily_telemetry.jsonl"
    )
    tel_rows = _dedupe_telemetry_rows(raw_tel_rows)

    recent_rows: list[dict[str, Any]] = []
    prior_rows: list[dict[str, Any]] = []
    by_harness_rows: dict[str, list[dict[str, Any]]] = {}
    for r in tel_rows:
        dt = _parse_date(r.get("date"))
        if dt is None:
            continue
        if recent_start <= dt <= today:
            recent_rows.append(r)
            by_harness_rows.setdefault(str(r["harness"]), []).append(r)
        elif prior_start <= dt < recent_start:
            prior_rows.append(r)

    recent_stats = _window_friction(recent_rows)
    prior_stats = _window_friction(prior_rows)
    by_harness_stats = {
        h: _window_friction(hrows) for h, hrows in sorted(by_harness_rows.items())
    }

    friction_delta_pct: float | None = None
    if (
        recent_stats["friction_per_conv"] is not None
        and prior_stats["friction_per_conv"] is not None
        and prior_stats["friction_per_conv"] > 0
    ):
        friction_delta_pct = round(
            (
                (recent_stats["friction_per_conv"] - prior_stats["friction_per_conv"])
                / prior_stats["friction_per_conv"]
            )
            * 100.0,
            1,
        )

    dec_rows, dec_malformed = _read_jsonl_nofollow(mem_abs / "metrics" / "decisions.jsonl")
    legacy_dec_path = mem_abs / "metrics" / "dream_decisions.jsonl"
    legacy_rows, legacy_malformed = _read_jsonl_nofollow(legacy_dec_path)
    if legacy_rows or legacy_malformed:
        dec_rows.extend(legacy_rows)
        dec_malformed += legacy_malformed

    dec_counts = {k: 0 for k in sorted(VALID_ACTIONS)}
    for r in dec_rows:
        act = str(r.get("action") or "").lower()
        if act in dec_counts:
            dec_counts[act] += 1
    total_dec = sum(dec_counts.values())
    acceptance_rate = (
        round((dec_counts["approve"] + dec_counts["prune"]) / total_dec, 4)
        if total_dec
        else None
    )
    prune_rate = round(dec_counts["prune"] / total_dec, 4) if total_dec else None
    acceptance_pct = round(acceptance_rate * 100.0, 1) if acceptance_rate is not None else None
    prune_pct = round(prune_rate * 100.0, 1) if prune_rate is not None else None

    effective_pointers = (
        list(pointer_paths)
        if pointer_paths is not None
        else _default_pointer_paths(env=env, home=home)
    )
    hygiene = _inspect_memory_hygiene(mem_abs, effective_pointers)
    eval_curves, eval_cases_count = _inspect_eval_curves(mem_abs)

    benchmark_summaries: list[str] = []
    if (
        benchmarks_results_dir is not None
        and benchmarks_results_dir.is_dir()
        and not benchmarks_results_dir.is_symlink()
    ):
        for sm in sorted(benchmarks_results_dir.glob("*/summary.md")):
            if sm.is_file() and not sm.is_symlink() and not sm.parent.is_symlink():
                benchmark_summaries.append(str(sm))

    total_days = len({r["date"] for r in tel_rows})
    has_overfit = any(c["overfit_warning"] for c in eval_curves)
    has_positive_eval = any(
        (c["holdout_delta"] is not None and c["holdout_delta"] > 0)
        or (
            c["holdout_delta"] is None
            and not c["overfit_warning"]
            and c["kept_iters"] > 0
            and c["baseline_dev"] is not None
            and c["current_dev"] is not None
            and c["current_dev"] > c["baseline_dev"]
        )
        for c in eval_curves
    )
    bloat_violated = bool(hygiene["bloat_violations"])

    if bloat_violated or has_overfit or (friction_delta_pct is not None and friction_delta_pct > 20.0):
        verdict = "REGRESSING (PRUNE)"
    elif total_days < 4 and not eval_curves:
        verdict = "INSUFFICIENT DATA"
    elif (friction_delta_pct is not None and friction_delta_pct <= -10.0) or has_positive_eval:
        verdict = "IMPROVING"
    else:
        verdict = "FLAT (TUNE SIGNAL)"

    iso_year, iso_week, _ = ref_now.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"
    generated_at = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")

    md = _render_report_markdown(
        week_id=week_id,
        verdict=verdict,
        generated_at=generated_at,
        window_days=window_days,
        recent_stats=recent_stats,
        prior_stats=prior_stats,
        by_harness_stats=by_harness_stats,
        friction_delta_pct=friction_delta_pct,
        total_dec=total_dec,
        acceptance_pct=acceptance_pct,
        prune_pct=prune_pct,
        hygiene=hygiene,
        eval_cases_count=eval_cases_count,
        eval_curves=eval_curves,
        benchmark_summaries=benchmark_summaries,
    )

    report_path: Path | None = None
    if write_report:
        reports_dir = ensure_dir_nofollow(mem_abs / "reports", mode=0o700)
        report_path = reports_dir / f"{week_id}.md"
        atomic_write_text(report_path, md, mode=0o600)

    return {
        "generated_at": generated_at,
        "week_id": week_id,
        "weeks": weeks,
        "verdict": verdict,
        "report_path": str(report_path) if report_path is not None else None,
        "markdown": md,
        "telemetry": {
            "total_days": total_days,
            "malformed_lines": tel_malformed,
            "recent": recent_stats,
            "prior": prior_stats,
            "recent_7d": recent_stats,
            "prior_7d": prior_stats,
            "by_harness": by_harness_stats,
            "friction_delta_pct": friction_delta_pct,
        },
        "decisions": {
            "total": total_dec,
            "counts": dec_counts,
            "acceptance_rate": acceptance_rate,
            "prune_rate": prune_rate,
            "acceptance_pct": acceptance_pct,
            "prune_pct": prune_pct,
            "malformed_lines": dec_malformed,
        },
        "hygiene": hygiene,
        "eval_cases_count": eval_cases_count,
        "eval_curves": eval_curves,
        "benchmark_summaries": benchmark_summaries,
    }
