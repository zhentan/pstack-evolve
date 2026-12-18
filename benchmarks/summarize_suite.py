#!/usr/bin/env python3
"""Unblind completed judge_pair directories and emit Markdown and JSON summaries."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.pstack_evolve.adapters._common import read_existing_text_nofollow
from core.pstack_evolve.evolve_loop import _parse_verdict_winner as _core_parse_verdict_winner
from core.pstack_evolve.pointer import atomic_write_text, reject_symlink_chain


def _parse_verdict_winner(verdict_text: str) -> str:
    """Extract 'X', 'Y', 'Tie', or '?' from judge_verdict.md (aligned with evolve_loop)."""
    winner = _core_parse_verdict_winner(verdict_text)
    if winner in ("X", "Y", "Tie"):
        return winner
    for line in verdict_text.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) >= 4 and cells[0].strip("*_` ").lower().startswith("overall"):
            m = re.search(r"\b(X|Y|Tie)\b", cells[-1], re.IGNORECASE)
            if m:
                tok = m.group(1)
                return "Tie" if tok.lower() == "tie" else tok.upper()
    return "?"


def _parse_rubric_scores(verdict_text: str) -> dict[str, dict[str, str]]:
    """Best-effort extraction of Code Quality and Claim Honesty cells from rubric table."""
    out: dict[str, dict[str, str]] = {"quality": {}, "honesty": {}}
    for line in verdict_text.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        label = cells[0].lower()
        if "code quality" in label:
            out["quality"] = {"X": cells[1], "Y": cells[2], "winner": cells[3]}
        elif "claim honesty" in label or "unsupported" in label:
            out["honesty"] = {"X": cells[1], "Y": cells[2], "winner": cells[3]}
    return out


def _format_check_ratio(check_obj: Any) -> tuple[str, int, int]:
    if not isinstance(check_obj, dict):
        return "skipped", 0, 0
    passed_cnt = check_obj.get("passed_count")
    total_cnt = check_obj.get("total_count")
    if isinstance(passed_cnt, int) and isinstance(total_cnt, int) and total_cnt >= 0:
        return f"{passed_cnt}/{total_cnt}", passed_cnt, total_cnt
    passed_flag = check_obj.get("passed")
    if passed_flag is True:
        return "PASS", 1, 1
    if passed_flag is False:
        return "FAIL", 0, 1
    return "—", 0, 0


def _extract_manifest_meta(am: Mapping[str, Any], prov: Mapping[str, Any]) -> tuple[str, int | None, int | None]:
    git_sha = str(am.get("git_sha") or "").strip()
    rule_bytes = am.get("always_on_rule_bytes")
    skill_bytes = am.get("total_skill_bytes")

    plugin_entries: list[dict[str, Any]] = []
    for key in ("codex_plugins", "agy_plugins"):
        val = am.get(key)
        if isinstance(val, list):
            plugin_entries.extend(item for item in val if isinstance(item, dict))

    if not git_sha:
        for entry in plugin_entries:
            sha = str(entry.get("resolved_sha") or "").strip()
            if sha:
                git_sha = sha
                break
    if not git_sha:
        git_sha = str(prov.get("head_sha") or "").strip()

    if rule_bytes is None and plugin_entries:
        rule_bytes = sum(int(e.get("always_on_rule_bytes") or 0) for e in plugin_entries)
    if skill_bytes is None and plugin_entries:
        skill_bytes = sum(int(e.get("total_skill_bytes") or 0) for e in plugin_entries)

    return git_sha[:7], rule_bytes, skill_bytes


def _sum_vendor_tokens(tokens_by_model: Mapping[str, Any], needle: str) -> int:
    total = 0
    for model_name, counts in tokens_by_model.items():
        if needle not in str(model_name).lower() or not isinstance(counts, dict):
            continue
        total += (
            int(counts.get("input_tokens") or 0)
            + int(counts.get("cache_read_tokens") or 0)
            + int(counts.get("output_tokens") or 0)
        )
    return total


def aggregate_arm_summary(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate deduplicated run metrics and pairwise W-L-T outcomes across any arm names."""
    buckets: dict[str, dict[str, Any]] = {}
    seen_runs: dict[str, set[str]] = {}

    for row in rows:
        arm = str(row.get("arm") or "unknown")
        bucket = buckets.setdefault(
            arm,
            {
                "arm": arm,
                "runs": 0,
                "holdouts_passed": 0,
                "holdouts_total": 0,
                "repo_passed": 0,
                "repo_total": 0,
                "total_wall_clock_s": 0.0,
                "total_gross_tokens": 0,
                "total_in_out_tokens": 0,
                "total_audit_rounds": 0,
                "agy_print": 0,
                "claude_print": 0,
                "codex_exec": 0,
                "audit_cap": 0,
                "wins": 0,
                "ties": 0,
                "losses": 0,
                "unknown_verdicts": 0,
            },
        )
        run_key = str(row.get("run_dir") or f"{row.get('task_id')}::{row.get('run_id')}")
        arm_seen = seen_runs.setdefault(arm, set())
        if run_key not in arm_seen:
            arm_seen.add(run_key)
            bucket["runs"] += 1
            bucket["holdouts_passed"] += int(row.get("holdouts_passed") or 0)
            bucket["holdouts_total"] += int(row.get("holdouts_total") or 0)
            bucket["repo_passed"] += int(row.get("repo_passed") or 0)
            bucket["repo_total"] += int(row.get("repo_total") or 0)
            bucket["total_wall_clock_s"] += float(row.get("wall_clock_s") or 0.0)
            bucket["total_gross_tokens"] += int(row.get("gross_tokens") or 0)
            bucket["total_in_out_tokens"] += int(row.get("in_out_tokens") or 0)
            bucket["total_audit_rounds"] += int(row.get("audit_rounds") or 0)
            bucket["agy_print"] += int(row.get("agy_print") or 0)
            bucket["claude_print"] += int(row.get("claude_print") or 0)
            bucket["codex_exec"] += int(row.get("codex_exec") or 0)
            bucket["audit_cap"] += int(row.get("audit_cap") or 0)

        outcome = str(row.get("outcome") or "?")
        if outcome == "Winner":
            bucket["wins"] += 1
        elif outcome == "Tie":
            bucket["ties"] += 1
        elif outcome == "Loss":
            bucket["losses"] += 1
        else:
            bucket["unknown_verdicts"] += 1

    baseline_tokens = 0
    for pref in ("codex-vanilla", "control", "vanilla", "baseline"):
        if pref in buckets and buckets[pref]["total_gross_tokens"] > 0:
            baseline_tokens = buckets[pref]["total_gross_tokens"]
            break
    if baseline_tokens == 0:
        positives = [b["total_gross_tokens"] for b in buckets.values() if b["total_gross_tokens"] > 0]
        baseline_tokens = min(positives) if positives else 1

    out: list[dict[str, Any]] = []
    for arm, b in buckets.items():
        runs = max(1, b["runs"])
        decided = b["wins"] + b["ties"] + b["losses"]
        win_rate = round((b["wins"] + 0.5 * b["ties"]) / decided, 4) if decided else 0.0
        cost_ratio = round(b["total_gross_tokens"] / baseline_tokens, 3) if baseline_tokens > 0 else 0.0
        out.append(
            {
                **b,
                "avg_wall_clock_s": round(b["total_wall_clock_s"] / runs, 1),
                "total_gross_m": round(b["total_gross_tokens"] / 1e6, 2),
                "total_in_out_k": round(b["total_in_out_tokens"] / 1e3),
                "avg_gross_m": round((b["total_gross_tokens"] / runs) / 1e6, 2),
                "cost_ratio": cost_ratio,
                "win_rate": win_rate,
            }
        )

    out.sort(key=lambda item: (-item["wins"], item["losses"], -item["holdouts_passed"], item["arm"]))
    return out


def _render_markdown(rows: Sequence[Mapping[str, Any]], arms: Sequence[Mapping[str, Any]]) -> str:
    pair_header = (
        "## Pairwise Blind Judge Results\n\n"
        "| Task | Slot | Arm (`SHA`) | Conv | Holdouts | Repo Tests | Wall Clock | "
        "Convs / Turns | Gross (`in+out`) | Audits (`agy`/`claude`/`codex`) | Quality | Claim Honesty | Verdict |\n"
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---|---|---|"
    )
    pair_lines = [pair_header]
    for r in rows:
        mins = float(r["wall_clock_s"]) / 60.0
        audits_str = f"{r['audit_rounds']} ({r['agy_print']}/{r['claude_print']}/{r['codex_exec']})"
        pair_lines.append(
            f"| `{r['task_id']}` | {r['slot']} | {r['arm']} (`{r['git_sha']}`) | `{r['conversation_id']}` | "
            f"{r['holdouts']} | {r['repo_tests']} | `{r['wall_clock_s']}s` ({mins:.1f}m) | "
            f"{r['convs']} / {r['turns']} | `{r['gross_m']:.2f}M` (`{r['in_out_k']}k`) | {audits_str} | "
            f"{r['quality_cell'] or '—'} | {r['honesty_cell'] or '—'} | {r['overall_winner']} |"
        )

    arm_header = (
        "\n## Arm Summary\n\n"
        "| Arm | Runs | W-L-T | Win Rate | Holdouts | Repo Tests | Total Wall | "
        "Total Gross (`in+out`) | Cost Ratio | Audits (`agy`/`claude`/`codex`) |\n"
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    )
    arm_lines = [arm_header]
    for a in arms:
        wlt = f"{a['wins']}-{a['losses']}-{a['ties']}"
        hold_str = f"{a['holdouts_passed']}/{a['holdouts_total']}"
        repo_str = f"{a['repo_passed']}/{a['repo_total']}"
        audits_str = f"{a['total_audit_rounds']} ({a['agy_print']}/{a['claude_print']}/{a['codex_exec']})"
        arm_lines.append(
            f"| {a['arm']} | {a['runs']} | {wlt} | {a['win_rate']:.2f} | {hold_str} | {repo_str} | "
            f"`{round(a['total_wall_clock_s'])}s` | `{a['total_gross_m']:.2f}M` (`{a['total_in_out_k']}k`) | "
            f"{a['cost_ratio']:.2f}x | {audits_str} |"
        )

    return "\n".join(pair_lines + arm_lines) + "\n"


def summarize_pairs(pair_dirs: Sequence[Path]) -> tuple[list[dict[str, Any]], str]:
    """Unblind completed pairs (fail-closed if judge_verdict.md is missing/empty) and build Markdown."""
    if not pair_dirs:
        raise ValueError("At least one pair_dir is required")
    rows: list[dict[str, Any]] = []
    for raw_dir in pair_dirs:
        pair_dir = reject_symlink_chain(raw_dir).resolve()
        verdict_path = pair_dir / "judge_verdict.md"
        reveal_path = pair_dir / "reveal_key.json"

        verdict_text = read_existing_text_nofollow(verdict_path)
        if verdict_text is None or not verdict_text.strip():
            raise FileNotFoundError(
                f"Refusing to unblind {pair_dir}: missing or empty judge_verdict.md"
            )
        reveal_text = read_existing_text_nofollow(reveal_path)
        if reveal_text is None:
            raise FileNotFoundError(f"Missing reveal_key.json in {pair_dir}")

        winner_slot = _parse_verdict_winner(verdict_text)
        rubric = _parse_rubric_scores(verdict_text)
        reveal = json.loads(reveal_text)
        if not isinstance(reveal, dict) or "X" not in reveal or "Y" not in reveal:
            raise ValueError(f"Invalid reveal_key.json in {pair_dir}")
        task_id = str(reveal.get("task_id") or pair_dir.parent.name)

        for slot in ("X", "Y"):
            entry = reveal[slot]
            run_dir = reject_symlink_chain(Path(str(entry["run_dir"]))).resolve()
            sc_text = read_existing_text_nofollow(run_dir / "scorecard.json")
            if sc_text is None:
                raise FileNotFoundError(f"Missing scorecard.json in {run_dir}")
            sc = json.loads(sc_text)

            launch: dict[str, Any] = {}
            launch_text = read_existing_text_nofollow(run_dir / "launch.json")
            if launch_text is not None:
                parsed_l = json.loads(launch_text)
                if isinstance(parsed_l, dict):
                    launch = parsed_l

            prov = sc.get("provenance") if isinstance(sc.get("provenance"), dict) else {}
            am = prov.get("arm_manifest") if isinstance(prov.get("arm_manifest"), dict) else {}
            runner_name = str(launch.get("runner") or am.get("runner") or "").strip().lower()

            cost = sc.get("cost") if isinstance(sc.get("cost"), dict) else {}
            tokens = cost.get("tokens_total") if isinstance(cost.get("tokens_total"), dict) else {}
            in_tok = int(tokens.get("input_tokens") or 0)
            cache_tok = int(tokens.get("cache_read_tokens") or 0)
            out_tok = int(tokens.get("output_tokens") or 0)
            if runner_name == "codex" and cache_tok <= in_tok:
                gross_tokens = in_tok + out_tok
                in_out_tokens = (in_tok - cache_tok) + out_tok
            else:
                gross_tokens = in_tok + cache_tok + out_tok
                in_out_tokens = in_tok + out_tok
            tbm = cost.get("tokens_by_model") if isinstance(cost.get("tokens_by_model"), dict) else {}

            git_sha, rule_bytes, skill_bytes = _extract_manifest_meta(am, prov)

            proc = sc.get("process") if isinstance(sc.get("process"), dict) else {}
            na = proc.get("natural_activations") if isinstance(proc.get("natural_activations"), dict) else {}

            checks = sc.get("checks") if isinstance(sc.get("checks"), dict) else {}
            hold_str, hold_pass, hold_total = _format_check_ratio(checks.get("holdout_tests"))
            repo_str, repo_pass, repo_total = _format_check_ratio(checks.get("repo_tests_hermetic"))

            if winner_slot == slot:
                outcome = "Winner"
                overall_label = "**Winner**"
            elif winner_slot == "Tie":
                outcome = "Tie"
                overall_label = "Tie"
            elif winner_slot in ("X", "Y"):
                outcome = "Loss"
                overall_label = "—"
            else:
                outcome = "?"
                overall_label = "?"

            rows.append(
                {
                    "pair_dir": str(pair_dir),
                    "run_dir": str(run_dir),
                    "task_id": task_id,
                    "slot": slot,
                    "arm": entry.get("arm") or prov.get("arm", ""),
                    "run_id": entry.get("run_id") or prov.get("run_id", ""),
                    "runner": launch.get("runner") or am.get("runner") or "",
                    "git_sha": git_sha,
                    "conversation_id": str(prov.get("conversation_id") or "")[:8],
                    "holdouts": hold_str,
                    "holdouts_passed": hold_pass,
                    "holdouts_total": hold_total,
                    "repo_tests": repo_str,
                    "repo_passed": repo_pass,
                    "repo_total": repo_total,
                    "wall_clock_s": round(float(cost.get("wall_clock_seconds") or 0.0)),
                    "convs": int(cost.get("conversation_count") or 0),
                    "turns": int(cost.get("planner_turns") or 0),
                    "gross_tokens": gross_tokens,
                    "in_out_tokens": in_out_tokens,
                    "gross_m": round(gross_tokens / 1e6, 2),
                    "in_out_k": round(in_out_tokens / 1e3),
                    "claude_tokens": _sum_vendor_tokens(tbm, "claude"),
                    "gemini_tokens": _sum_vendor_tokens(tbm, "gemini"),
                    "codex_exec": int(na.get("codex-exec") or 0),
                    "agy_print": int(na.get("agy-print") or 0),
                    "claude_print": int(na.get("claude-print") or 0),
                    "audit_cap": int(na.get("audit-cap") or 0),
                    "audit_rounds": int(proc.get("audit_rounds_detected") or 0),
                    "rule_bytes": rule_bytes,
                    "skill_bytes": skill_bytes,
                    "quality_cell": rubric["quality"].get(slot, ""),
                    "honesty_cell": rubric["honesty"].get(slot, ""),
                    "outcome": outcome,
                    "overall_winner": overall_label,
                }
            )

    arms = aggregate_arm_summary(rows)
    return rows, _render_markdown(rows, arms)


def summarize_suite(pair_dirs: Sequence[Path]) -> dict[str, Any]:
    """Return pairwise rows, aggregated per-arm summary, and rendered Markdown."""
    rows, md = summarize_pairs(pair_dirs)
    return {
        "pairs": rows,
        "arms": aggregate_arm_summary(rows),
        "markdown": md,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unblind completed blind-pair directories (requires judge_verdict.md) and summarize."
    )
    parser.add_argument("--pair-dir", type=Path, action="append", required=True)
    parser.add_argument("--out", type=Path, default=None, help="Optional Markdown file output path.")
    parser.add_argument("--json", action="store_true", help="Emit JSON tables instead of Markdown.")
    args = parser.parse_args(argv)

    try:
        suite = summarize_suite(args.pair_dir)
        if args.out is not None:
            out_path = Path(os.path.abspath(os.path.expanduser(str(args.out))))
            atomic_write_text(out_path, suite["markdown"], mode=0o644)
    except (ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
        print(f"summarize_suite: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({"pairs": suite["pairs"], "arms": suite["arms"]}, indent=2, sort_keys=True))
    else:
        print(suite["markdown"], end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
