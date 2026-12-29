"""Unified stdlib CLI for pstack-evolve (works as `-m core.pstack_evolve.cli` or standalone script)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _PKG_PARENT = str(Path(__file__).resolve().parent.parent)
    if _PKG_PARENT not in sys.path:
        sys.path.insert(0, _PKG_PARENT)
    __package__ = "pstack_evolve"

from .adapters import get_adapters
from .adapters._common import resolve_home
from .evolve_loop import (
    commit_candidate,
    decide_iteration,
    finalize_evolve,
    init_evolve_state,
    run_personal_loop,
)
from .memory import init_memory_repo
from .pointer import atomic_write_text
from .project_docs import (
    check_project_docs,
    init_project_docs,
    init_research_brief,
    locate_project_docs,
)
from .report import (
    VALID_ACTIONS,
    VALID_CATEGORIES,
    add_eval_case,
    generate_weekly_report,
    record_decision,
)
from .signals import (
    AUDIT_SPIKE_THRESHOLD,
    DEFAULT_RETRY_THRESHOLD,
    DEFAULT_ROUTINE_ID,
    append_routine_run_log,
    render_dream_markdown,
    run_dream_scan,
)


def _default_projects_root() -> Path:
    return resolve_home() / "Projects"


def _default_memory_dir(projects_root: Path) -> Path:
    env_mem = os.environ.get("PSTACK_MEMORY_DIR", "").strip()
    if env_mem:
        return Path(os.path.abspath(os.path.expanduser(env_mem)))
    return projects_root / ".pstack-evolve" / "memory"


def _default_templates_dir() -> Path:
    here = Path(__file__).resolve()
    candidates = [here.parents[1] / "templates"]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "schema" / "templates")
        candidates.append(here.parents[2] / "templates")
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0]


def _resolve_mem_and_projects(args: argparse.Namespace) -> tuple[Path, Path]:
    proot = (
        Path(os.path.abspath(os.path.expanduser(args.projects_root)))
        if getattr(args, "projects_root", None) is not None
        else _default_projects_root()
    )
    mem_raw = getattr(args, "memory_dir", None)
    if mem_raw is not None:
        mem = Path(os.path.abspath(os.path.expanduser(mem_raw)))
    else:
        mem = _default_memory_dir(proot)
    return mem, proot


def _output_format(args: argparse.Namespace) -> str:
    if getattr(args, "json", False):
        return "json"
    return str(getattr(args, "format", "json") or "json").lower()


def _handle_init(args: argparse.Namespace) -> int:
    mem_dir, proot = _resolve_mem_and_projects(args)
    tpl_dir = (
        Path(os.path.abspath(os.path.expanduser(args.templates_dir)))
        if args.templates_dir is not None
        else _default_templates_dir()
    )
    res = init_memory_repo(
        memory_dir=mem_dir,
        projects_root=proot,
        templates_dir=tpl_dir,
        seed_projects=args.seed_projects,
    )

    pointers: list[dict[str, Any]] = []
    schedules: list[dict[str, Any]] = []

    if args.write_pointer or args.write_schedule:
        adapters = get_adapters(args.harnesses)
        if args.write_pointer:
            for adapter in adapters:
                kw: dict[str, Any] = {}
                if adapter.name == "antigravity" and args.rule_path is not None:
                    kw["rule_path"] = args.rule_path
                elif adapter.name == "codex":
                    if args.codex_dir is not None:
                        kw["codex_home"] = args.codex_dir
                    if args.codex_account is not None:
                        kw["codex_account"] = args.codex_account
                    if args.agents_path is not None:
                        kw["agents_path"] = args.agents_path
                pr = adapter.install_pointer(mem_dir, **kw)
                pointers.append(
                    {
                        "harness": pr.harness,
                        "path": str(pr.path),
                        "bytes": pr.bytes,
                        "changed": pr.changed,
                    }
                )

        if args.write_schedule:
            if args.schedule_harness:
                sched_adapters = get_adapters(args.schedule_harness)
            else:
                agy = [a for a in adapters if a.name == "antigravity"]
                sched_adapters = agy if agy else adapters[:1]
            for adapter in sched_adapters:
                kw = {
                    "projects_root": proot,
                    "cron": args.cron,
                    "cli_path": Path(__file__).resolve(),
                }
                if args.tz is not None:
                    kw["tz"] = args.tz
                if adapter.name == "antigravity" and args.sidecar_dir is not None:
                    kw["sidecar_dir"] = args.sidecar_dir
                elif adapter.name == "codex":
                    kw["schedule_format"] = args.schedule_format
                    if args.systemd_dir is not None:
                        kw["systemd_dir"] = args.systemd_dir
                    if args.codex_dir is not None:
                        kw["codex_home"] = args.codex_dir
                    if args.codex_account is not None:
                        kw["codex_account"] = args.codex_account
                sr = adapter.install_schedule(mem_dir, **kw)
                schedules.append(
                    {
                        "harness": sr.harness,
                        "written_paths": [str(p) for p in sr.written_paths],
                        "activation_hint": sr.activation_hint,
                        "warnings": sr.warnings,
                    }
                )

    res["pointers"] = pointers
    res["schedules"] = schedules
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


def _handle_dream(args: argparse.Namespace) -> int:
    if args.log_run is not None:
        log_path = append_routine_run_log(
            state_dir=args.state_dir,
            result=args.log_run,
            note=args.note,
            routine_id=args.routine_id,
        )
        print(json.dumps({"logged": str(log_path), "result": args.log_run}, indent=2, sort_keys=True))
        return 0

    mem_dir, proot = _resolve_mem_and_projects(args)
    report = run_dream_scan(
        memory_dir=mem_dir,
        projects_root=proot,
        harnesses=args.harnesses,
        since_hours=args.hours,
        write_telemetry=not args.no_write_telemetry,
        codex_home=args.codex_dir,
        codex_account=args.codex_account,
        offline_transcripts_dir=args.offline_transcripts_dir,
        state_dir=args.state_dir,
        retry_threshold=args.retry_threshold,
        audit_spike_threshold=args.audit_spike_threshold,
    )
    if _output_format(args) == "markdown":
        print(render_dream_markdown(report))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def _handle_decide(args: argparse.Namespace) -> int:
    mem_dir, _ = _resolve_mem_and_projects(args)
    row = record_decision(
        memory_dir=mem_dir,
        proposal_id=args.proposal_id,
        action=args.action,
        target=args.target,
        reason=args.reason,
        harness=args.harness,
        category=args.category,
        date=args.date,
    )
    print(json.dumps(row, indent=2, sort_keys=True))
    return 0


def _handle_add_case(args: argparse.Namespace) -> int:
    mem_dir, _ = _resolve_mem_and_projects(args)
    case_path = add_eval_case(
        memory_dir=mem_dir,
        slug=args.slug,
        source_session=args.source_session,
        failure_summary=args.failure_summary,
        expected_behavior=args.expected_behavior,
        force=args.force,
    )
    print(json.dumps({"case_path": str(case_path)}, indent=2, sort_keys=True))
    return 0


def _handle_report(args: argparse.Namespace) -> int:
    mem_dir, _ = _resolve_mem_and_projects(args)
    rep = generate_weekly_report(
        memory_dir=mem_dir,
        weeks=args.weeks,
        pointer_paths=args.pointer_paths,
        benchmarks_results_dir=args.benchmarks_results,
        write_report=not args.no_write,
    )
    if args.out is not None:
        atomic_write_text(args.out, rep["markdown"], mode=0o600)
    if _output_format(args) == "markdown":
        print(rep["markdown"], end="")
    else:
        print(json.dumps(rep, indent=2, sort_keys=True))
    return 0


def _handle_evolve_skill(args: argparse.Namespace) -> int:
    sub = args.evolve_cmd
    if sub == "init":
        out = init_evolve_state(
            mode=args.mode,
            repo=args.repo,
            target_file=args.target_file,
            state_dir=args.state_dir,
            target_prefix=args.target_prefix,
            max_step_bytes=args.max_step_bytes,
            max_total_bytes=args.max_total_bytes,
            max_cost_ratio=args.max_cost_ratio,
            max_consecutive_reverts=args.max_consecutive_reverts,
            dev_tasks=args.dev_tasks,
            holdout_tasks=args.holdout_tasks,
            eval_dir=args.eval_dir,
            allow_protected_branch=args.allow_protected_branch,
        )
    elif sub == "commit-candidate":
        out = commit_candidate(
            repo=args.repo,
            state_dir=args.state_dir,
            hypothesis=args.hypothesis,
        )
    elif sub == "decide":
        out = decide_iteration(
            repo=args.repo,
            state_dir=args.state_dir,
            candidate_runs=args.candidate_runs,
            pair_dirs=args.pair_dirs,
            restore_cmd=args.restore_cmd,
        )
    elif sub == "finalize":
        out = finalize_evolve(
            repo=args.repo,
            state_dir=args.state_dir,
            baseline_holdouts=args.baseline_holdouts,
            final_holdouts=args.final_holdouts,
            restore_cmd=args.restore_cmd,
        )
    else:
        out = run_personal_loop(
            repo_root=args.repo,
            target_file=args.target_file,
            eval_dir=args.eval_dir,
            proposer_cmd=args.proposer_cmd,
            runner_cmd=args.runner_cmd,
            grader_cmd=args.grader_cmd,
            runner_vendor=args.runner_vendor,
            allow_same_vendor_grader=args.allow_same_vendor_grader,
            target_prefix=args.target_prefix,
            max_iters=args.max_iters,
            runs_per_case=args.runs_per_case,
            target_pass_rate=args.target_pass_rate,
            max_step_bytes=args.max_step_bytes,
            max_total_bytes=args.max_total_bytes,
            max_cost_ratio=args.max_cost_ratio,
            max_consecutive_reverts=args.max_consecutive_reverts,
        )
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def _handle_project(args: argparse.Namespace) -> int:
    mem_dir, _ = _resolve_mem_and_projects(args)
    sub = args.project_cmd
    if sub == "locate":
        out = locate_project_docs(
            repo_dir=args.repo,
            memory_dir=mem_dir,
            scope=args.scope,
        )
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0
    if sub == "init":
        tpl_dir = (
            Path(os.path.abspath(os.path.expanduser(args.templates_dir)))
            if args.templates_dir is not None
            else _default_templates_dir()
        )
        out = init_project_docs(
            repo_dir=args.repo,
            memory_dir=mem_dir,
            scope=args.scope,
            kind=args.kind,
            templates_dir=tpl_dir,
        )
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0
    if sub == "check":
        out = check_project_docs(
            repo_dir=args.repo,
            memory_dir=mem_dir,
            scope=args.scope,
            max_lines=args.max_lines,
        )
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0 if out["ok"] else 2
    tpl_dir = (
        Path(os.path.abspath(os.path.expanduser(args.templates_dir)))
        if args.templates_dir is not None
        else _default_templates_dir()
    )
    out = init_research_brief(
        repo_dir=args.repo,
        memory_dir=mem_dir,
        slug=args.slug,
        scope=args.scope,
        title=args.title,
        templates_dir=tpl_dir,
        force=args.force,
    )
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pstack-evolve",
        description="Unified multi-harness pstack-evolve CLI (memory, dreaming, reporting, and skill evolution).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize private memory repo and optional pointers/schedules.")
    p_init.add_argument("--memory-dir", "--dir", type=Path, default=None, dest="memory_dir")
    p_init.add_argument("--projects-root", type=Path, default=None)
    p_init.add_argument("--templates-dir", type=Path, default=None)
    p_init.add_argument("--seed-projects", action="store_true", dest="seed_projects", default=True)
    p_init.add_argument("--no-seed-projects", action="store_false", dest="seed_projects")
    p_init.add_argument("--write-pointer", action="store_true")
    p_init.add_argument("--write-schedule", action="store_true")
    p_init.add_argument("--harnesses", "--harness", default="auto", dest="harnesses")
    p_init.add_argument("--schedule-harness", default=None)
    p_init.add_argument("--codex-dir", type=Path, default=None)
    p_init.add_argument("--codex-account", default=None)
    p_init.add_argument("--rule-path", type=Path, default=None)
    p_init.add_argument("--agents-path", type=Path, default=None)
    p_init.add_argument("--sidecar-dir", type=Path, default=None)
    p_init.add_argument("--systemd-dir", type=Path, default=None)
    p_init.add_argument("--schedule-format", choices=("systemd", "cron"), default="systemd")
    p_init.add_argument("--tz", default=None)
    p_init.add_argument("--cron", default="0 23 * * *")
    p_init.add_argument("--format", choices=("json", "markdown"), default="json")
    p_init.add_argument("--json", action="store_true")

    # dream
    p_dream = sub.add_parser("dream", help="Scan cross-harness sessions and update daily telemetry.")
    p_dream.add_argument("--memory-dir", type=Path, default=None)
    p_dream.add_argument("--projects-root", type=Path, default=None)
    p_dream.add_argument("--harnesses", default="auto")
    p_dream.add_argument("--hours", "--since-hours", type=int, default=24, dest="hours")
    p_dream.add_argument("--no-write-telemetry", action="store_true")
    p_dream.add_argument("--codex-dir", type=Path, default=None)
    p_dream.add_argument("--codex-account", default=None)
    p_dream.add_argument("--offline-transcripts-dir", type=Path, default=None)
    p_dream.add_argument("--state-dir", type=Path, default=None)
    p_dream.add_argument("--log-run", choices=("ok", "noop", "error", "escalated"), default=None)
    p_dream.add_argument("--note", default="")
    p_dream.add_argument("--routine-id", default=DEFAULT_ROUTINE_ID)
    p_dream.add_argument("--retry-threshold", type=int, default=DEFAULT_RETRY_THRESHOLD)
    p_dream.add_argument("--audit-spike-threshold", type=int, default=AUDIT_SPIKE_THRESHOLD)
    p_dream.add_argument("--format", choices=("json", "markdown"), default="json")
    p_dream.add_argument("--json", action="store_true")

    # decide
    p_dec = sub.add_parser("decide", help="Append a triage decision to metrics/decisions.jsonl.")
    p_dec.add_argument("--memory-dir", type=Path, default=None)
    p_dec.add_argument("--proposal-id", required=True)
    p_dec.add_argument("--action", required=True, choices=sorted(VALID_ACTIONS))
    p_dec.add_argument("--target", required=True)
    p_dec.add_argument("--reason", default="")
    p_dec.add_argument("--harness", default="shared")
    p_dec.add_argument("--category", default="", choices=["", *sorted(VALID_CATEGORIES)])
    p_dec.add_argument("--date", default=None)

    # add-case
    p_case = sub.add_parser("add-case", help="Scaffold a redacted failure-to-eval case.")
    p_case.add_argument("--memory-dir", type=Path, default=None)
    p_case.add_argument("--slug", "--case-id", required=True, dest="slug")
    p_case.add_argument("--source-session", default="manual")
    p_case.add_argument("--failure-summary", "--input", required=True, dest="failure_summary")
    p_case.add_argument("--expected-behavior", "--expected", required=True, dest="expected_behavior")
    p_case.add_argument("--force", action="store_true")

    # report
    p_rep = sub.add_parser("report", help="Generate the 3-layer weekly progress report.")
    p_rep.add_argument("--memory-dir", type=Path, default=None)
    p_rep.add_argument("--weeks", type=int, default=1)
    p_rep.add_argument(
        "--pointer-path",
        "--rule-path",
        type=Path,
        action="append",
        dest="pointer_paths",
        default=None,
    )
    p_rep.add_argument("--benchmarks-results", type=Path, default=None)
    p_rep.add_argument("--no-write", action="store_true")
    p_rep.add_argument("--write", action="store_true")
    p_rep.add_argument("--out", type=Path, default=None)
    p_rep.add_argument("--format", choices=("json", "markdown"), default="json")
    p_rep.add_argument("--json", action="store_true")

    # evolve-skill
    p_ev = sub.add_parser("evolve-skill", help="Run Mode A or Mode B eval-gated skill evolution.")
    ev_sub = p_ev.add_subparsers(dest="evolve_cmd", required=True)

    p_ev_init = ev_sub.add_parser("init", help="Initialize Mode A/B evolution state.")
    p_ev_init.add_argument("--mode", choices=("personal", "benchmark"), default="benchmark")
    p_ev_init.add_argument("--repo", type=Path, required=True)
    p_ev_init.add_argument("--target-file", required=True)
    p_ev_init.add_argument("--target-prefix", default="")
    p_ev_init.add_argument("--state-dir", type=Path, required=True)
    p_ev_init.add_argument("--eval-dir", type=Path, default=None)
    p_ev_init.add_argument("--dev-task", action="append", default=[], dest="dev_tasks")
    p_ev_init.add_argument("--holdout-task", action="append", default=[], dest="holdout_tasks")
    p_ev_init.add_argument("--max-step-bytes", type=int, default=1024)
    p_ev_init.add_argument("--max-total-bytes", type=int, default=4096)
    p_ev_init.add_argument("--max-cost-ratio", type=float, default=1.25)
    p_ev_init.add_argument("--max-consecutive-reverts", type=int, default=3)
    p_ev_init.add_argument("--allow-protected-branch", action="store_true")

    p_ev_cc = ev_sub.add_parser("commit-candidate", help="Validate edit lock & commit candidate.")
    p_ev_cc.add_argument("--repo", type=Path, required=True)
    p_ev_cc.add_argument("--state-dir", type=Path, required=True)
    p_ev_cc.add_argument("--hypothesis", required=True)

    p_ev_dec = ev_sub.add_parser("decide", help="Apply KEEP/REVERT gate on candidate runs & pairs.")
    p_ev_dec.add_argument("--repo", type=Path, required=True)
    p_ev_dec.add_argument("--state-dir", type=Path, required=True)
    p_ev_dec.add_argument("--candidate-run", type=Path, action="append", required=True, dest="candidate_runs")
    p_ev_dec.add_argument("--pair-dir", type=Path, action="append", required=True, dest="pair_dirs")
    p_ev_dec.add_argument("--restore-cmd", default=None)

    p_ev_fin = ev_sub.add_parser("finalize", help="Compare locked holdouts and record verdict.")
    p_ev_fin.add_argument("--repo", type=Path, required=True)
    p_ev_fin.add_argument("--state-dir", type=Path, required=True)
    p_ev_fin.add_argument("--baseline-holdout", type=Path, action="append", required=True, dest="baseline_holdouts")
    p_ev_fin.add_argument("--final-holdout", type=Path, action="append", required=True, dest="final_holdouts")
    p_ev_fin.add_argument("--restore-cmd", default=None)

    p_ev_run = ev_sub.add_parser("run-personal", help="Run Mode A keep-or-revert personal loop.")
    p_ev_run.add_argument("--repo", type=Path, required=True)
    p_ev_run.add_argument("--target-file", required=True)
    p_ev_run.add_argument("--eval-dir", type=Path, required=True)
    p_ev_run.add_argument("--target-prefix", default="")
    p_ev_run.add_argument(
        "--runner-vendor",
        default="auto",
        choices=("auto", "agy", "codex", "claude", "antigravity", "gemini"),
    )
    p_ev_run.add_argument("--proposer-cmd", default=None)
    p_ev_run.add_argument("--runner-cmd", default=None)
    p_ev_run.add_argument("--grader-cmd", default=None)
    p_ev_run.add_argument("--allow-same-vendor-grader", action="store_true")
    p_ev_run.add_argument("--max-iters", type=int, default=10)
    p_ev_run.add_argument("--runs-per-case", type=int, default=1)
    p_ev_run.add_argument("--target-pass-rate", type=float, default=0.95)
    p_ev_run.add_argument("--max-step-bytes", type=int, default=1024)
    p_ev_run.add_argument("--max-total-bytes", type=int, default=4096)
    p_ev_run.add_argument("--max-cost-ratio", type=float, default=1.25)
    p_ev_run.add_argument("--max-consecutive-reverts", type=int, default=3)

    # project (per-repo /design-principles, /project-goals, /empirical-research)
    p_proj = sub.add_parser(
        "project",
        help="Locate, scaffold, and lint per-project principles, goals, and empirical research briefs.",
    )
    proj_sub = p_proj.add_subparsers(dest="project_cmd", required=True)

    p_ploc = proj_sub.add_parser("locate", help="Resolve per-project principles/goals/research paths.")
    p_ploc.add_argument("--repo", type=Path, default=Path("."))
    p_ploc.add_argument("--memory-dir", type=Path, default=None)
    p_ploc.add_argument("--scope", choices=("auto", "repo", "private"), default="auto")

    p_pinit = proj_sub.add_parser("init", help="Idempotently scaffold design-principles.md and/or project-goals.md.")
    p_pinit.add_argument("--repo", type=Path, default=Path("."))
    p_pinit.add_argument("--memory-dir", type=Path, default=None)
    p_pinit.add_argument("--scope", choices=("auto", "repo", "private"), default="repo")
    p_pinit.add_argument("--kind", choices=("principles", "goals", "all"), default="all")
    p_pinit.add_argument("--templates-dir", type=Path, default=None)

    p_pchk = proj_sub.add_parser("check", help="Lint project principles and goals for bloat, placeholders, and structure.")
    p_pchk.add_argument("--repo", type=Path, default=Path("."))
    p_pchk.add_argument("--memory-dir", type=Path, default=None)
    p_pchk.add_argument("--scope", choices=("auto", "repo", "private"), default="auto")
    p_pchk.add_argument("--max-lines", type=int, default=80)

    p_pres = proj_sub.add_parser("research-init", help="Scaffold an empirical research brief linked to principles and goals.")
    p_pres.add_argument("--repo", type=Path, default=Path("."))
    p_pres.add_argument("--memory-dir", type=Path, default=None)
    p_pres.add_argument("--slug", required=True)
    p_pres.add_argument("--title", default=None)
    p_pres.add_argument("--scope", choices=("auto", "repo", "private"), default="auto")
    p_pres.add_argument("--templates-dir", type=Path, default=None)
    p_pres.add_argument("--force", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            return _handle_init(args)
        if args.cmd == "dream":
            return _handle_dream(args)
        if args.cmd == "decide":
            return _handle_decide(args)
        if args.cmd == "add-case":
            return _handle_add_case(args)
        if args.cmd == "report":
            return _handle_report(args)
        if args.cmd == "evolve-skill":
            return _handle_evolve_skill(args)
        if args.cmd == "project":
            return _handle_project(args)
    except (ValueError, RuntimeError, FileNotFoundError, FileExistsError, OSError, subprocess.CalledProcessError) as exc:
        print(f"pstack-evolve: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
