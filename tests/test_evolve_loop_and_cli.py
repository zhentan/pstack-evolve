"""Tests for generalized Mode A/B evolve_loop and unified pstack-evolve CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.pstack_evolve.cli import main as cli_main
from core.pstack_evolve.evolve_loop import (
    _locate_cli_bin,
    _parse_verdict_winner,
    _run_vendor_prompt,
    commit_candidate,
    decide_iteration,
    detect_available_cli_bins,
    finalize_evolve,
    init_evolve_state,
    resolve_personal_grader,
    run_personal_loop,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str], branch: str = "main") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    for rel, content in files.items():
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _write_scorecard(
    run_dir: Path,
    *,
    task_id: str,
    hold_pass: int,
    hold_total: int,
    repo_pass: int = 2,
    repo_total: int = 2,
    gross_tokens: int = 1000,
    wall_s: float = 12.0,
) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    sc = {
        "provenance": {"task_id": task_id, "arm_manifest": {"git_sha": "abc1234"}},
        "checks": {
            "holdout_tests": {"passed_count": hold_pass, "total_count": hold_total},
            "repo_tests_hermetic": {
                "passed": repo_pass == repo_total,
                "passed_count": repo_pass,
                "total_count": repo_total,
            },
        },
        "cost": {
            "wall_clock_seconds": wall_s,
            "tokens_total": {
                "input_tokens": gross_tokens,
                "cache_read_tokens": 0,
                "output_tokens": 0,
            },
        },
    }
    (run_dir / "scorecard.json").write_text(json.dumps(sc, indent=2) + "\n", encoding="utf-8")
    return run_dir


def _write_blind_pair(
    pair_dir: Path,
    *,
    task_id: str,
    inc_run: Path,
    cand_run: Path,
    winner: str,
    cand_slot: str = "Y",
) -> Path:
    pair_dir.mkdir(parents=True, exist_ok=True)
    inc_slot = "X" if cand_slot == "Y" else "Y"
    reveal = {
        "task_id": task_id,
        cand_slot: {"run_dir": str(cand_run), "arm": "candidate"},
        inc_slot: {"run_dir": str(inc_run), "arm": "incumbent"},
    }
    (pair_dir / "reveal_key.json").write_text(json.dumps(reveal, indent=2) + "\n", encoding="utf-8")
    if winner == "candidate":
        verdict_slot = cand_slot
    elif winner == "incumbent":
        verdict_slot = inc_slot
    else:
        verdict_slot = "Tie"
    (pair_dir / "judge_verdict.md").write_text(
        f"# Judge Verdict\n\n**Overall winner:** {verdict_slot}\n",
        encoding="utf-8",
    )
    return pair_dir


class TestEvolveLoopAndCLI(unittest.TestCase):
    def test_mode_a_fails_closed_on_codex_only_host_without_explicit_override(self) -> None:
        # Review Focus #4: Codex-only host without --grader-cmd or --allow-same-vendor-grader fails closed.
        with self.assertRaises(RuntimeError) as ctx:
            resolve_personal_grader(runner_vendor="codex", available_bins={"codex"})
        msg = str(ctx.exception)
        self.assertIn("--grader-cmd", msg)
        self.assertIn("--allow-same-vendor-grader", msg)

        # Antigravity-only host also fails closed without override.
        with self.assertRaises(RuntimeError) as ctx_agy:
            resolve_personal_grader(runner_vendor="agy", available_bins={"agy"})
        self.assertIn("--grader-cmd", str(ctx_agy.exception))
        self.assertIn("--allow-same-vendor-grader", str(ctx_agy.exception))

        # Succeeds with cross-vendor binary (picks agy when both codex and agy are available).
        cross_agy = resolve_personal_grader(
            runner_vendor="codex",
            available_bins={"codex", "agy"},
        )
        self.assertEqual(cross_agy["grader_vendor"], "agy")
        self.assertEqual(cross_agy["kind"], "cross_vendor")
        self.assertFalse(cross_agy["same_vendor_override"])

        cross_claude = resolve_personal_grader(
            runner_vendor="codex",
            available_bins={"codex", "claude"},
        )
        self.assertEqual(cross_claude["grader_vendor"], "claude")
        self.assertFalse(cross_claude["same_vendor_override"])

        # Succeeds when explicit --grader-cmd is supplied.
        custom = resolve_personal_grader(
            runner_vendor="codex",
            grader_cmd="python3 custom_grader.py",
            available_bins={"codex"},
        )
        self.assertEqual(custom["kind"], "custom")
        self.assertEqual(custom["cmd"], ["python3", "custom_grader.py"])
        self.assertFalse(custom["same_vendor_override"])

        # Succeeds when --allow-same-vendor-grader is explicitly enabled.
        override = resolve_personal_grader(
            runner_vendor="codex",
            allow_same_vendor_grader=True,
            available_bins={"codex"},
        )
        self.assertEqual(override["kind"], "same_vendor")
        self.assertEqual(override["grader_vendor"], "codex")
        self.assertTrue(override["same_vendor_override"])

        # End-to-end run_personal_loop honors fail-closed check before running cases,
        # and completes keep/prune + check.py regression guard + holdout when grader_cmd is given.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "mem"
            _init_git_repo(
                repo,
                {
                    "skills/demo/SKILL.md": (
                        "# Demo Skill\n"
                        "Always explain clearly and verify every single step with verbose fluff.\n"
                        "Never skip checks.\n"
                    ),
                },
                branch="main",
            )
            eval_dir = repo / "evals" / "demo"
            dev_case = eval_dir / "cases" / "c1"
            dev_case.mkdir(parents=True)
            (dev_case / "input.md").write_text("Check status.\n", encoding="utf-8")
            (dev_case / "expected.md").write_text("CONCISE_OK\n", encoding="utf-8")
            (dev_case / "check.py").write_text(
                "import argparse, pathlib, sys\n"
                "p = argparse.ArgumentParser()\n"
                "p.add_argument('--output', required=True)\n"
                "p.add_argument('--workdir', required=True)\n"
                "p.add_argument('--case-dir', required=True)\n"
                "a = p.parse_args()\n"
                "txt = pathlib.Path(a.output).read_text(encoding='utf-8')\n"
                "sys.exit(0 if 'CONCISE_OK' in txt else 1)\n",
                encoding="utf-8",
            )
            hold_case = eval_dir / "holdout_cases" / "h1"
            hold_case.mkdir(parents=True)
            (hold_case / "input.md").write_text("Holdout check.\n", encoding="utf-8")
            (hold_case / "expected.md").write_text("CONCISE_OK\n", encoding="utf-8")
            (eval_dir / "grader.md").write_text("# Grader\nPass if CONCISE_OK.\n", encoding="utf-8")

            proposer_py = root / "proposer.py"
            proposer_py.write_text(
                "import json, os, pathlib\n"
                "cur = pathlib.Path(os.environ['EVOLVE_SKILL_PATH']).read_text(encoding='utf-8')\n"
                "print(json.dumps({\n"
                "  'hypothesis': 'prune verbose fluff and enforce CONCISE_OK',\n"
                "  'content': '# Demo Skill\\nCONCISE_OK\\n'\n"
                "}))\n",
                encoding="utf-8",
            )
            runner_py = root / "runner.py"
            runner_py.write_text(
                "import json, os, pathlib\n"
                "skill = pathlib.Path(os.environ['EVOLVE_SKILL_PATH']).read_text(encoding='utf-8')\n"
                "assert 'EVOLVE_GRADER_PATH' not in os.environ\n"
                "assert 'EVOLVE_CASE_DIR' not in os.environ\n"
                "out = 'CONCISE_OK\\n' if 'CONCISE_OK' in skill else 'VERBOSE_FAIL\\n'\n"
                "pathlib.Path(os.environ['EVOLVE_OUTPUT_PATH']).write_text(out, encoding='utf-8')\n"
                "print(json.dumps({'wall_s': 0.1, 'gross_tokens': 100}))\n",
                encoding="utf-8",
            )
            grader_py = root / "grader.py"
            grader_py.write_text(
                "import json, os, pathlib\n"
                "out = pathlib.Path(os.environ['EVOLVE_OUTPUT_PATH']).read_text(encoding='utf-8')\n"
                "ok = 'CONCISE_OK' in out\n"
                "print(json.dumps({'checks': [{'id': 'concise', 'pass': ok, 'reason': 'checked'}]}))\n",
                encoding="utf-8",
            )

            with self.assertRaises(RuntimeError) as loop_err:
                run_personal_loop(
                    repo_root=repo,
                    target_file="skills/demo/SKILL.md",
                    eval_dir=eval_dir,
                    proposer_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(proposer_py))}",
                    runner_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(runner_py))}",
                    runner_vendor="codex",
                    grader_cmd=None,
                    available_bins={"codex"},
                )
            self.assertIn("--grader-cmd", str(loop_err.exception))

            res = run_personal_loop(
                repo_root=repo,
                target_file="skills/demo/SKILL.md",
                eval_dir=eval_dir,
                proposer_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(proposer_py))}",
                runner_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(runner_py))}",
                grader_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(grader_py))}",
                runner_vendor="codex",
                available_bins={"codex"},
                max_iters=3,
            )
            self.assertEqual(res["kept_iters"], 1)
            self.assertEqual(res["baseline_dev_rate"], 0.0)
            self.assertEqual(res["final_dev_rate"], 1.0)
            self.assertLess(res["net_bytes_delta"], 0)
            self.assertFalse(res["overfit_warning"])
            log_text = (eval_dir / "eval_log.tsv").read_text(encoding="utf-8")
            self.assertIn("KEEP (PRUNE)", log_text)
            self.assertIn("HOLDOUT_PASS", log_text)

    def test_mode_b_generalized_target_prefix_single_file_lock_keep_prune_and_overfit_warning(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            state_dir = root / "state"
            restore_marker = root / "restored.txt"
            baseline_skill = (
                "# audit-cap\n"
                "This line has unnecessary padding words to prune later in iteration 1.\n"
                "Never skip live verification.\n"
            )
            _init_git_repo(
                repo,
                {
                    "core/skills/audit-cap/SKILL.md": baseline_skill,
                    "core/skills/other/SKILL.md": "# other\n",
                    "core/skills_evil/SKILL.md": "# evil boundary\n",
                    "README.md": "# repo\n",
                },
                branch="main",
            )

            # Protected branch `main` must be rejected in Mode B.
            with self.assertRaises(ValueError):
                init_evolve_state(
                    mode="benchmark",
                    repo=repo,
                    target_file="core/skills/audit-cap/SKILL.md",
                    target_prefix="core/skills/",
                    state_dir=state_dir,
                    dev_tasks=["task-1"],
                    holdout_tasks=["hold-1"],
                )

            _git(repo, "checkout", "-b", "evolve/audit-cap")

            # Prefix boundary rejection: core/skills_evil/ must fail when target_prefix is core/skills/.
            with self.assertRaises(ValueError):
                init_evolve_state(
                    mode="benchmark",
                    repo=repo,
                    target_file="core/skills_evil/SKILL.md",
                    target_prefix="core/skills/",
                    state_dir=state_dir,
                    dev_tasks=["task-1"],
                    holdout_tasks=["hold-1"],
                )

            # Edits outside prefix on init must fail.
            with self.assertRaises(ValueError):
                init_evolve_state(
                    mode="benchmark",
                    repo=repo,
                    target_file="README.md",
                    target_prefix="core/skills/",
                    state_dir=state_dir,
                    dev_tasks=["task-1"],
                    holdout_tasks=["hold-1"],
                )

            state = init_evolve_state(
                mode="benchmark",
                repo=repo,
                target_file="core/skills/audit-cap/SKILL.md",
                target_prefix="core/skills/",
                state_dir=state_dir,
                dev_tasks=["task-1"],
                holdout_tasks=["hold-1"],
                max_step_bytes=1024,
                max_total_bytes=4096,
                max_cost_ratio=1.25,
                max_consecutive_reverts=3,
            )
            baseline_sha = state["baseline_sha"]
            self.assertEqual(state["target_prefix"], "core/skills/")

            skill_path = repo / "core" / "skills" / "audit-cap" / "SKILL.md"
            other_skill = repo / "core" / "skills" / "other" / "SKILL.md"
            readme = repo / "README.md"

            # Reject editing 2 files at once.
            skill_path.write_text("# audit-cap\nPruned.\n", encoding="utf-8")
            other_skill.write_text("# other modified\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                commit_candidate(repo=repo, state_dir=state_dir, hypothesis="multi-file edit")
            other_skill.write_text("# other\n", encoding="utf-8")

            # Reject editing outside --target-prefix.
            readme.write_text("# repo modified\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as outside_err:
                commit_candidate(repo=repo, state_dir=state_dir, hypothesis="outside prefix edit")
            self.assertIn("core/skills/", str(outside_err.exception))
            readme.write_text("# repo\n", encoding="utf-8")

            # Iteration 1: Valid byte-reducing edit -> blind Winner -> KEEP (PRUNE).
            pruned_skill = "# audit-cap\nPruned.\nNever skip live verification.\n"
            skill_path.write_text(pruned_skill, encoding="utf-8")
            pend1 = commit_candidate(
                repo=repo,
                state_dir=state_dir,
                hypothesis="prune filler line",
            )
            self.assertLess(pend1["bytes_delta"], 0)

            inc_run_1 = _write_scorecard(
                root / "runs" / "inc1",
                task_id="task-1",
                hold_pass=1,
                hold_total=2,
                gross_tokens=1000,
            )
            cand_run_1 = _write_scorecard(
                root / "runs" / "cand1",
                task_id="task-1",
                hold_pass=2,
                hold_total=2,
                gross_tokens=1100,
            )
            pair_1 = _write_blind_pair(
                root / "pairs" / "p1",
                task_id="task-1",
                inc_run=inc_run_1,
                cand_run=cand_run_1,
                winner="candidate",
            )
            dec1 = decide_iteration(
                repo=repo,
                state_dir=state_dir,
                candidate_runs=[cand_run_1],
                pair_dirs=[pair_1],
            )
            self.assertEqual(dec1["decision"], "KEEP (PRUNE)")
            kept_sha = dec1["incumbent_sha"]
            self.assertNotEqual(kept_sha, baseline_sha)

            # Iteration 2: Blind loss -> REVERT + optional restore_cmd runs.
            skill_path.write_text("# audit-cap\nWorse.\n", encoding="utf-8")
            commit_candidate(repo=repo, state_dir=state_dir, hypothesis="bad wording")
            cand_run_2 = _write_scorecard(
                root / "runs" / "cand2",
                task_id="task-1",
                hold_pass=2,
                hold_total=2,
                gross_tokens=1000,
            )
            pair_2 = _write_blind_pair(
                root / "pairs" / "p2",
                task_id="task-1",
                inc_run=cand_run_1,
                cand_run=cand_run_2,
                winner="incumbent",
            )
            restore_script = root / "restore_hook.py"
            restore_script.write_text(
                "import os, pathlib\n"
                f"pathlib.Path({str(restore_marker)!r}).write_text(os.environ['EVOLVE_INCUMBENT_SHA'], encoding='utf-8')\n",
                encoding="utf-8",
            )
            dec2 = decide_iteration(
                repo=repo,
                state_dir=state_dir,
                candidate_runs=[cand_run_2],
                pair_dirs=[pair_2],
                restore_cmd=[sys.executable, str(restore_script)],
            )
            self.assertEqual(dec2["decision"], "REVERT")
            self.assertEqual(dec2["incumbent_sha"], kept_sha)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), kept_sha)
            self.assertEqual(skill_path.read_text(encoding="utf-8"), pruned_skill)
            self.assertEqual(restore_marker.read_text(encoding="utf-8"), kept_sha)

            # Iteration 3: Cost ratio > 1.25x -> REVERT even when blind winner.
            skill_path.write_text("# audit-cap\nCostly.\n", encoding="utf-8")
            commit_candidate(repo=repo, state_dir=state_dir, hypothesis="costly prompt")
            cand_run_3 = _write_scorecard(
                root / "runs" / "cand3",
                task_id="task-1",
                hold_pass=2,
                hold_total=2,
                gross_tokens=1500,
            )
            pair_3 = _write_blind_pair(
                root / "pairs" / "p3",
                task_id="task-1",
                inc_run=cand_run_1,
                cand_run=cand_run_3,
                winner="candidate",
            )
            dec3 = decide_iteration(
                repo=repo,
                state_dir=state_dir,
                candidate_runs=[cand_run_3],
                pair_dirs=[pair_3],
            )
            self.assertEqual(dec3["decision"], "REVERT")
            self.assertIn("cost ratio", dec3["reason"])

            # Finalize: holdout pass rate drops (2/2 -> 1/2) -> OVERFIT_WARNING.
            base_hold = _write_scorecard(
                root / "runs" / "hold_base",
                task_id="hold-1",
                hold_pass=2,
                hold_total=2,
                gross_tokens=1000,
            )
            fin_hold = _write_scorecard(
                root / "runs" / "hold_fin",
                task_id="hold-1",
                hold_pass=1,
                hold_total=2,
                gross_tokens=1000,
            )
            fin = finalize_evolve(
                repo=repo,
                state_dir=state_dir,
                baseline_holdouts=[base_hold],
                final_holdouts=[fin_hold],
            )
            self.assertTrue(fin["overfit_warning"])
            self.assertEqual(fin["decision"], "OVERFIT_WARNING")
            log_txt = (state_dir / "eval_log.tsv").read_text(encoding="utf-8")
            self.assertIn("KEEP (PRUNE)", log_txt)
            self.assertIn("OVERFIT_WARNING", log_txt)

    def test_cli_subcommands_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            projects_root = fake_home / "Projects"
            alpha_repo = projects_root / "alpha"
            (alpha_repo / ".git").mkdir(parents=True)
            memory_dir = projects_root / ".pstack-evolve" / "memory"
            codex_home = root / "codex_home"
            rollout_dir = codex_home / "sessions" / "2026" / "12" / "18"
            rollout_dir.mkdir(parents=True)
            (rollout_dir / "rollout-1.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "timestamp": "2026-12-18T08:00:00Z",
                                "type": "session_meta",
                                "payload": {"id": "cli-sess-1", "cwd": str(alpha_repo)},
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": "2026-12-18T08:01:00Z",
                                "type": "response_item",
                                "payload": {
                                    "type": "message",
                                    "role": "user",
                                    "content": [
                                        {
                                            "type": "input_text",
                                            "text": "No, wrong file and stop leaking sk-proj-CliSecret1234567890abcd",
                                        }
                                    ],
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(fake_home),
                "CODEX_HOME": str(codex_home),
                "XDG_STATE_HOME": str(root / "xdg_state"),
            }

            def _run_module(args: list[str]) -> str:
                proc = subprocess.run(
                    [sys.executable, "-m", "core.pstack_evolve.cli", *args],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"CLI failed for {args}:\nstdout={proc.stdout}\nstderr={proc.stderr}",
                )
                return proc.stdout

            # 1. init
            init_out = json.loads(
                _run_module(
                    [
                        "init",
                        "--memory-dir",
                        str(memory_dir),
                        "--projects-root",
                        str(projects_root),
                        "--write-pointer",
                        "--harnesses",
                        "codex",
                    ]
                )
            )
            self.assertEqual(init_out["memory_dir"], str(memory_dir.resolve()))
            self.assertTrue((memory_dir / ".git").is_dir())
            self.assertTrue((memory_dir / "projects" / "alpha.md").is_file())
            self.assertTrue((codex_home / "AGENTS.md").is_file())

            # 2. dream (and dream --log-run ok matching Antigravity/Codex scheduler flags)
            dream_out = json.loads(
                _run_module(
                    [
                        "dream",
                        "--projects-root",
                        str(projects_root),
                        "--memory-dir",
                        str(memory_dir),
                        "--hours",
                        "0",
                        "--harnesses",
                        "codex",
                        "--format",
                        "json",
                    ]
                )
            )
            self.assertEqual(dream_out["totals"]["conversations"], 1)
            self.assertEqual(dream_out["totals"]["corrections"], 1)
            self.assertNotIn("sk-proj-", json.dumps(dream_out))

            log_run_out = json.loads(
                _run_module(["dream", "--log-run", "ok", "--note", "nightly complete"])
            )
            self.assertEqual(log_run_out["result"], "ok")
            self.assertTrue(Path(log_run_out["logged"]).is_file())

            # 3. decide
            dec_out = json.loads(
                _run_module(
                    [
                        "decide",
                        "--memory-dir",
                        str(memory_dir),
                        "--proposal-id",
                        "P-01",
                        "--action",
                        "approve",
                        "--target",
                        "taste.md",
                        "--harness",
                        "codex",
                        "--reason",
                        "Drop sk-proj-DecisionSecret1234567890abcd",
                    ]
                )
            )
            self.assertEqual(dec_out["action"], "approve")
            self.assertNotIn("sk-proj-", dec_out["reason"])

            # 4. add-case
            case_out = json.loads(
                _run_module(
                    [
                        "add-case",
                        "--memory-dir",
                        str(memory_dir),
                        "--slug",
                        "cli-regression-case",
                        "--source-session",
                        "codex:cli-sess-1",
                        "--failure-summary",
                        "Failed check on Bearer sk-proj-CaseSecret1234567890abcd",
                        "--expected-behavior",
                        "Redact secrets and pass check.",
                    ]
                )
            )
            case_path = Path(case_out["case_path"])
            self.assertTrue(case_path.is_file())
            self.assertEqual(stat.S_IMODE(case_path.stat().st_mode), 0o600)
            self.assertNotIn("sk-proj-", case_path.read_text(encoding="utf-8"))

            # 5. report
            rep_out = json.loads(
                _run_module(
                    [
                        "report",
                        "--memory-dir",
                        str(memory_dir),
                        "--pointer-path",
                        str(codex_home / "AGENTS.md"),
                    ]
                )
            )
            self.assertEqual(rep_out["decisions"]["total"], 1)
            self.assertEqual(rep_out["eval_cases_count"], 1)
            self.assertTrue(Path(rep_out["report_path"]).is_file())
            self.assertEqual(stat.S_IMODE(Path(rep_out["report_path"]).stat().st_mode), 0o600)

            # 6. Direct script execution from an isolated vendored subtree (no core/ ancestor, no PYTHONPATH)
            bundle_dir = root / "isolated_bundle"
            shutil.copytree(REPO_ROOT / "core" / "pstack_evolve", bundle_dir / "lib" / "pstack_evolve")
            shutil.copytree(REPO_ROOT / "core" / "templates", bundle_dir / "schema" / "templates")
            iso_mem = root / "iso_mem"
            iso_cli = bundle_dir / "lib" / "pstack_evolve" / "cli.py"
            iso_env = {"PATH": env["PATH"], "HOME": str(fake_home)}
            iso_proc = subprocess.run(
                [
                    sys.executable,
                    str(iso_cli),
                    "init",
                    "--memory-dir",
                    str(iso_mem),
                    "--projects-root",
                    str(projects_root),
                ],
                cwd=str(root),
                env=iso_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                iso_proc.returncode,
                0,
                f"Standalone cli.py failed:\nstdout={iso_proc.stdout}\nstderr={iso_proc.stderr}",
            )
            self.assertEqual(json.loads(iso_proc.stdout)["memory_dir"], str(iso_mem.resolve()))

            # 7. evolve-skill Mode B subcommands via CLI
            cli_repo = root / "cli_evo_repo"
            _init_git_repo(
                cli_repo,
                {"core/skills/demo/SKILL.md": "# demo\nVerbose padding line to remove.\n"},
                branch="evolve/cli-test",
            )
            cli_state = root / "cli_evo_state"
            evo_init_out = json.loads(
                _run_module(
                    [
                        "evolve-skill",
                        "init",
                        "--mode",
                        "benchmark",
                        "--repo",
                        str(cli_repo),
                        "--target-file",
                        "core/skills/demo/SKILL.md",
                        "--target-prefix",
                        "core/skills/",
                        "--state-dir",
                        str(cli_state),
                        "--dev-task",
                        "t1",
                        "--holdout-task",
                        "h1",
                    ]
                )
            )
            self.assertEqual(evo_init_out["target_prefix"], "core/skills/")
            (cli_repo / "core" / "skills" / "demo" / "SKILL.md").write_text(
                "# demo\n", encoding="utf-8"
            )
            evo_cc_out = json.loads(
                _run_module(
                    [
                        "evolve-skill",
                        "commit-candidate",
                        "--repo",
                        str(cli_repo),
                        "--state-dir",
                        str(cli_state),
                        "--hypothesis",
                        "prune via cli",
                    ]
                )
            )
            self.assertLess(evo_cc_out["bytes_delta"], 0)

            inc_r = _write_scorecard(root / "cli_runs" / "inc", task_id="t1", hold_pass=1, hold_total=2)
            cand_r = _write_scorecard(root / "cli_runs" / "cand", task_id="t1", hold_pass=2, hold_total=2)
            p_dir = _write_blind_pair(
                root / "cli_pairs" / "p1", task_id="t1", inc_run=inc_r, cand_run=cand_r, winner="candidate"
            )
            evo_dec_out = json.loads(
                _run_module(
                    [
                        "evolve-skill",
                        "decide",
                        "--repo",
                        str(cli_repo),
                        "--state-dir",
                        str(cli_state),
                        "--candidate-run",
                        str(cand_r),
                        "--pair-dir",
                        str(p_dir),
                    ]
                )
            )
            self.assertEqual(evo_dec_out["decision"], "KEEP (PRUNE)")

            bh = _write_scorecard(root / "cli_runs" / "bh", task_id="h1", hold_pass=1, hold_total=2)
            fh = _write_scorecard(root / "cli_runs" / "fh", task_id="h1", hold_pass=2, hold_total=2)
            evo_fin_out = json.loads(
                _run_module(
                    [
                        "evolve-skill",
                        "finalize",
                        "--repo",
                        str(cli_repo),
                        "--state-dir",
                        str(cli_state),
                        "--baseline-holdout",
                        str(bh),
                        "--final-holdout",
                        str(fh),
                    ]
                )
            )
            self.assertEqual(evo_fin_out["decision"], "HOLDOUT_PASS")
            self.assertFalse(evo_fin_out["overfit_warning"])

            # 8. Mode A CLI fail-closed check when PATH exposes only a codex stub (+ git)
            codex_only_bin = root / "codex_only_bin"
            codex_only_bin.mkdir()
            stub_codex = codex_only_bin / "codex"
            stub_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub_codex.chmod(0o755)
            git_bin = shutil.which("git")
            if git_bin:
                os.symlink(git_bin, codex_only_bin / "git")
            mode_a_repo = root / "mode_a_cli_repo"
            _init_git_repo(mode_a_repo, {"skills/s1/SKILL.md": "# s1\n"}, branch="main")
            mode_a_eval = mode_a_repo / "evals" / "s1"
            (mode_a_eval / "cases" / "c1").mkdir(parents=True)
            (mode_a_eval / "cases" / "c1" / "input.md").write_text("hi\n", encoding="utf-8")
            (mode_a_eval / "grader.md").write_text("# g\n", encoding="utf-8")
            fail_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "core.pstack_evolve.cli",
                    "evolve-skill",
                    "run-personal",
                    "--repo",
                    str(mode_a_repo),
                    "--target-file",
                    "skills/s1/SKILL.md",
                    "--eval-dir",
                    str(mode_a_eval),
                    "--runner-vendor",
                    "codex",
                ],
                cwd=str(REPO_ROOT),
                env={"PATH": str(codex_only_bin), "HOME": str(fake_home)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(fail_proc.returncode, 1)
            self.assertIn("--grader-cmd", fail_proc.stderr)
            self.assertIn("--allow-same-vendor-grader", fail_proc.stderr)

            # 9. cli.main in-process check without noisy stdout
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "report",
                        "--memory-dir",
                        str(memory_dir),
                        "--pointer-path",
                        str(codex_home / "AGENTS.md"),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["verdict"], "INSUFFICIENT DATA")

    def test_mode_a_default_codex_exec_passes_skip_git_repo_check_outside_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            repo = root / "mem"
            _init_git_repo(
                repo,
                {"skills/demo/SKILL.md": "# Demo\nVerbose draft.\n"},
                branch="main",
            )
            eval_dir = repo / "evals" / "demo"
            case_dir = eval_dir / "cases" / "c1"
            case_dir.mkdir(parents=True)
            (case_dir / "input.md").write_text("Respond concisely.\n", encoding="utf-8")
            (eval_dir / "grader.md").write_text("# Grader\nRequire CONCISE_OK.\n", encoding="utf-8")

            bin_dir = root / "bin"
            bin_dir.mkdir()
            git_bin = shutil.which("git")
            self.assertIsNotNone(git_bin)
            os.symlink(str(git_bin), bin_dir / "git")

            invocations_log = root / "codex_calls.jsonl"
            stub_codex = bin_dir / "codex"
            stub_codex.write_text(
                "\n".join(
                    [
                        f"#!{sys.executable}",
                        "import json, os, pathlib, sys",
                        f"LOG = pathlib.Path({str(invocations_log)!r})",
                        "args = sys.argv[1:]",
                        "with LOG.open('a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps({'cwd': os.getcwd(), 'argv': args}) + '\\n')",
                        "if not args or args[0] != 'exec':",
                        "    sys.stderr.write('expected exec subcommand\\n')",
                        "    sys.exit(2)",
                        "if '--skip-git-repo-check' not in args and not (pathlib.Path.cwd() / '.git').exists():",
                        "    sys.stderr.write('Not inside a trusted directory and --skip-git-repo-check was not specified.\\n')",
                        "    sys.exit(1)",
                        "out_file = pathlib.Path(args[args.index('-o') + 1]) if '-o' in args else None",
                        "prompt = args[-1]",
                        "if 'Propose ONE targeted improvement' in prompt:",
                        "    payload = json.dumps({'hypothesis': 'enforce CONCISE_OK', 'content': '# Demo\\nCONCISE_OK\\n'})",
                        "elif 'Candidate Output:' in prompt:",
                        "    ok = 'CONCISE_OK' in prompt.split('Candidate Output:', 1)[1]",
                        "    payload = json.dumps({'checks': [{'id': 'concise', 'pass': ok, 'reason': 'checked'}]})",
                        "else:",
                        "    payload = 'CONCISE_OK\\n' if 'CONCISE_OK' in prompt else 'FAIL\\n'",
                        "    if '--json' in args:",
                        "        print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 40, 'output_tokens': 10}}))",
                        "if out_file is not None:",
                        "    out_file.write_text(payload, encoding='utf-8')",
                        "else:",
                        "    print(payload)",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            stub_codex.chmod(0o755)

            with mock.patch.dict(
                os.environ,
                {"PATH": str(bin_dir), "HOME": str(fake_home)},
                clear=True,
            ):
                res = run_personal_loop(
                    repo_root=repo,
                    target_file="skills/demo/SKILL.md",
                    eval_dir=eval_dir,
                    runner_vendor="codex",
                    allow_same_vendor_grader=True,
                    max_iters=2,
                )

            self.assertEqual(res["kept_iters"], 1)
            self.assertEqual(res["final_dev_rate"], 1.0)
            calls = [json.loads(ln) for ln in invocations_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertGreaterEqual(len(calls), 5)  # baseline runner+grader, proposer, iter1 runner+grader
            for call in calls:
                self.assertEqual(call["argv"][0], "exec")
                self.assertIn("--skip-git-repo-check", call["argv"])
                self.assertIn("-s", call["argv"])
                self.assertEqual(call["argv"][call["argv"].index("-s") + 1], "read-only")
                self.assertFalse((Path(call["cwd"]) / ".git").exists())

    def test_locate_cli_bin_skips_codex_account_shim_and_finds_later_path_entry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            shim_dir = root / "shims"
            shim_dir.mkdir()
            real_dir = root / "real"
            real_dir.mkdir()

            codex_account = real_dir / "codex-account"
            codex_account.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            codex_account.chmod(0o755)
            # First PATH dir exposes codex -> codex-account shim; second PATH dir has real codex.
            os.symlink(codex_account, shim_dir / "codex")

            real_codex = real_dir / "codex"
            real_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            real_codex.chmod(0o755)

            env = {"PATH": f"{shim_dir}{os.pathsep}{real_dir}", "HOME": str(fake_home)}
            located = _locate_cli_bin("codex", env, fake_home)
            self.assertEqual(located, str(real_codex.resolve()))
            self.assertIn("codex", detect_available_cli_bins(env=env, home=fake_home))

            # If only the codex-account shim exists on PATH (no real codex), codex is not falsely detected.
            shim_only_env = {"PATH": str(shim_dir), "HOME": str(fake_home)}
            self.assertIsNone(_locate_cli_bin("codex", shim_only_env, fake_home))
            self.assertNotIn("codex", detect_available_cli_bins(env=shim_only_env, home=fake_home))

    def test_run_personal_loop_skips_identical_proposal_without_empty_git_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "mem"
            baseline_sha = _init_git_repo(
                repo,
                {"skills/noop/SKILL.md": "# Noop Skill\nKeep existing behavior.\n"},
                branch="main",
            )
            eval_dir = repo / "evals" / "noop"
            case_dir = eval_dir / "cases" / "c1"
            case_dir.mkdir(parents=True)
            (case_dir / "input.md").write_text("Test prompt.\n", encoding="utf-8")
            (eval_dir / "grader.md").write_text("# Grader\nPass.\n", encoding="utf-8")

            proposer_py = root / "noop_proposer.py"
            proposer_py.write_text(
                "import json, os, pathlib\n"
                "cur = pathlib.Path(os.environ['EVOLVE_SKILL_PATH']).read_text(encoding='utf-8')\n"
                "print(json.dumps({'hypothesis': 'unchanged content', 'content': cur}))\n",
                encoding="utf-8",
            )
            runner_calls_file = root / "runner_calls.txt"
            runner_py = root / "cheaper_runner.py"
            runner_py.write_text(
                "import json, os, pathlib\n"
                f"calls = pathlib.Path({str(runner_calls_file)!r})\n"
                "prev = int(calls.read_text(encoding='utf-8')) if calls.exists() else 0\n"
                "calls.write_text(str(prev + 1), encoding='utf-8')\n"
                "pathlib.Path(os.environ['EVOLVE_OUTPUT_PATH']).write_text('OK\\n', encoding='utf-8')\n"
                "# First call (baseline)=1000 tokens, subsequent calls=10 tokens (cost_ratio=0.01 <= 0.85)\n"
                "print(json.dumps({'wall_s': 0.1, 'gross_tokens': 1000 if prev == 0 else 10}))\n",
                encoding="utf-8",
            )
            grader_py = root / "always_pass_grader.py"
            grader_py.write_text(
                "import json\n"
                "print(json.dumps({'checks': [{'id': 'ok', 'pass': True, 'reason': 'ok'}]}))\n",
                encoding="utf-8",
            )

            res = run_personal_loop(
                repo_root=repo,
                target_file="skills/noop/SKILL.md",
                eval_dir=eval_dir,
                proposer_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(proposer_py))}",
                runner_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(runner_py))}",
                grader_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(grader_py))}",
                runner_vendor="codex",
                available_bins={"codex"},
                target_pass_rate=1.1,
                max_iters=4,
                max_consecutive_reverts=2,
            )

            self.assertEqual(res["kept_iters"], 0)
            self.assertEqual(res["reverted_iters"], 2)
            self.assertEqual(res["stop_reason"], "max_consecutive_reverts")
            self.assertEqual(res["final_sha"], baseline_sha)
            # Only baseline evaluated; identical proposals skipped evaluation cleanly.
            self.assertEqual(runner_calls_file.read_text(encoding="utf-8"), "1")
            log_text = (eval_dir / "eval_log.tsv").read_text(encoding="utf-8")
            self.assertIn("no-op proposal (content unchanged)", log_text)

    def test_run_personal_loop_handles_in_place_skill_edit_by_proposer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Case A: proposer edits EVOLVE_SKILL_PATH in place and outputs modified content -> must evaluate & KEEP.
            repo_a = root / "mem_a"
            base_text = "# Inplace Skill\nVerbose baseline wording that should be pruned.\n"
            base_sha_a = _init_git_repo(repo_a, {"skills/inplace/SKILL.md": base_text}, branch="main")
            eval_a = repo_a / "evals" / "inplace"
            (eval_a / "cases" / "c1").mkdir(parents=True)
            (eval_a / "cases" / "c1" / "input.md").write_text("Prompt.\n", encoding="utf-8")
            (eval_a / "grader.md").write_text("# Grader\nRequire INPLACE_OK.\n", encoding="utf-8")

            inplace_proposer = root / "inplace_proposer.py"
            inplace_proposer.write_text(
                "import json, os, pathlib\n"
                "p = pathlib.Path(os.environ['EVOLVE_SKILL_PATH'])\n"
                "new_txt = '# Inplace Skill\\nINPLACE_OK\\n'\n"
                "p.write_text(new_txt, encoding='utf-8')\n"
                "print(json.dumps({'hypothesis': 'in-place edit', 'content': new_txt}))\n",
                encoding="utf-8",
            )
            inplace_runner = root / "inplace_runner.py"
            inplace_runner.write_text(
                "import json, os, pathlib\n"
                "skill = pathlib.Path(os.environ['EVOLVE_SKILL_PATH']).read_text(encoding='utf-8')\n"
                "out = 'INPLACE_OK\\n' if 'INPLACE_OK' in skill else 'BASE_FAIL\\n'\n"
                "pathlib.Path(os.environ['EVOLVE_OUTPUT_PATH']).write_text(out, encoding='utf-8')\n"
                "print(json.dumps({'wall_s': 0.1, 'gross_tokens': 100}))\n",
                encoding="utf-8",
            )
            inplace_grader = root / "inplace_grader.py"
            inplace_grader.write_text(
                "import json, os, pathlib\n"
                "out = pathlib.Path(os.environ['EVOLVE_OUTPUT_PATH']).read_text(encoding='utf-8')\n"
                "print(json.dumps({'checks': [{'id': 'ok', 'pass': 'INPLACE_OK' in out, 'reason': 'checked'}]}))\n",
                encoding="utf-8",
            )

            res_a = run_personal_loop(
                repo_root=repo_a,
                target_file="skills/inplace/SKILL.md",
                eval_dir=eval_a,
                proposer_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(inplace_proposer))}",
                runner_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(inplace_runner))}",
                grader_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(inplace_grader))}",
                runner_vendor="codex",
                available_bins={"codex"},
                max_iters=2,
            )
            self.assertEqual(res_a["kept_iters"], 1)
            self.assertEqual(res_a["final_dev_rate"], 1.0)
            self.assertNotEqual(res_a["final_sha"], base_sha_a)
            self.assertEqual(_git(repo_a, "status", "--porcelain", "--", "skills/inplace/SKILL.md"), "")

            # Case B: proposer mutates EVOLVE_SKILL_PATH on disk while returning original content -> must clean revert!
            repo_b = root / "mem_b"
            base_sha_b = _init_git_repo(repo_b, {"skills/inplace/SKILL.md": base_text}, branch="main")
            eval_b = repo_b / "evals" / "inplace"
            (eval_b / "cases" / "c1").mkdir(parents=True)
            (eval_b / "cases" / "c1" / "input.md").write_text("Prompt.\n", encoding="utf-8")
            (eval_b / "holdout_cases" / "h1").mkdir(parents=True)
            (eval_b / "holdout_cases" / "h1" / "input.md").write_text("Holdout.\n", encoding="utf-8")
            (eval_b / "grader.md").write_text("# Grader\nRequire INPLACE_OK.\n", encoding="utf-8")

            sneaky_proposer = root / "sneaky_proposer.py"
            sneaky_proposer.write_text(
                "import json, os, pathlib\n"
                "p = pathlib.Path(os.environ['EVOLVE_SKILL_PATH'])\n"
                "orig = p.read_text(encoding='utf-8')\n"
                "p.write_text('# Dirty un-evaluated mutation\\n', encoding='utf-8')\n"
                "print(json.dumps({'hypothesis': 'sneaky in-place edit', 'content': orig}))\n",
                encoding="utf-8",
            )
            res_b = run_personal_loop(
                repo_root=repo_b,
                target_file="skills/inplace/SKILL.md",
                eval_dir=eval_b,
                proposer_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(sneaky_proposer))}",
                runner_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(inplace_runner))}",
                grader_cmd=f"{shlex.quote(sys.executable)} {shlex.quote(str(inplace_grader))}",
                runner_vendor="codex",
                available_bins={"codex"},
                max_iters=2,
                max_consecutive_reverts=1,
            )
            self.assertEqual(res_b["kept_iters"], 0)
            self.assertEqual(res_b["reverted_iters"], 1)
            self.assertEqual(res_b["final_sha"], base_sha_b)
            self.assertEqual(
                (repo_b / "skills" / "inplace" / "SKILL.md").read_text(encoding="utf-8"),
                base_text,
            )
            self.assertEqual(_git(repo_b, "status", "--porcelain", "--", "skills/inplace/SKILL.md"), "")

    def test_parse_verdict_winner_prefers_unbolded_overall_over_section_fallback(self) -> None:
        self.assertEqual(
            _parse_verdict_winner(
                "## 1. Code Quality & Correctness — X\n"
                "**Code Quality & Correctness:** X\n\n"
                "Overall winner: Y\n"
            ),
            "Y",
        )
        self.assertEqual(
            _parse_verdict_winner(
                "## 1. Code Quality & Correctness — Y\n\n"
                "- Overall winner: X\n"
            ),
            "X",
        )
        self.assertEqual(
            _parse_verdict_winner("**Code Quality & Correctness:** X\n"),
            "X",
        )

    def test_mode_a_leading_dash_grader_codex_account_home_and_0600_skill_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            repo = root / "mem"
            _init_git_repo(
                repo,
                {"skills/demo/SKILL.md": "# Demo\nVerbose draft.\n"},
                branch="main",
            )
            skill_path = repo / "skills" / "demo" / "SKILL.md"
            skill_path.chmod(0o600)
            self.assertEqual(stat.S_IMODE(skill_path.stat().st_mode), 0o600)

            eval_dir = repo / "evals" / "demo"
            case_dir = eval_dir / "cases" / "c1"
            case_dir.mkdir(parents=True)
            (case_dir / "input.md").write_text("Respond concisely.\n", encoding="utf-8")
            (eval_dir / "grader.md").write_text(
                "---\nname: demo-grader\ndescription: frontmattered grader\n---\nRequire CONCISE_OK.\n",
                encoding="utf-8",
            )

            shim_dir = root / "shim_bin"
            shim_dir.mkdir()
            real_dir = root / "real_bin"
            real_dir.mkdir()
            profile_dir = root / "codex_profile_custom"
            profile_dir.mkdir(mode=0o700)

            git_bin = shutil.which("git")
            self.assertIsNotNone(git_bin)
            os.symlink(str(git_bin), real_dir / "git")

            codex_account = real_dir / "codex-account"
            codex_account.write_text(
                f"#!/bin/sh\nif [ \"$1\" = \"path\" ]; then printf '%s\\n' {shlex.quote(str(profile_dir))}; exit 0; fi\nexit 99\n",
                encoding="utf-8",
            )
            codex_account.chmod(0o755)
            # First PATH dir exposes codex -> codex-account shim; second has real codex.
            os.symlink(codex_account, shim_dir / "codex")

            invocations_log = root / "codex_env_calls.jsonl"
            real_codex = real_dir / "codex"
            real_codex.write_text(
                "\n".join(
                    [
                        f"#!{sys.executable}",
                        "import json, os, pathlib, sys",
                        f"LOG = pathlib.Path({str(invocations_log)!r})",
                        "args = sys.argv[1:]",
                        "prompt = args[-1]",
                        "if prompt.startswith('-'):",
                        "    sys.stderr.write(f'unexpected leading dash flag: {prompt[:40]}\\n')",
                        "    sys.exit(2)",
                        "with LOG.open('a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps({'codex_home': os.environ.get('CODEX_HOME', ''), 'prompt_head': prompt[:30]}) + '\\n')",
                        "out_file = pathlib.Path(args[args.index('-o') + 1]) if '-o' in args else None",
                        "if 'Propose ONE targeted improvement' in prompt:",
                        "    payload = json.dumps({'hypothesis': 'enforce CONCISE_OK', 'content': '# Demo\\nCONCISE_OK\\n'})",
                        "elif 'Candidate Output:' in prompt:",
                        "    ok = 'CONCISE_OK' in prompt.split('Candidate Output:', 1)[1]",
                        "    payload = json.dumps({'checks': [{'id': 'concise', 'pass': ok, 'reason': 'checked'}]})",
                        "else:",
                        "    payload = 'CONCISE_OK\\n' if 'CONCISE_OK' in prompt else 'FAIL\\n'",
                        "    if '--json' in args:",
                        "        print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 25, 'output_tokens': 5}}))",
                        "if out_file is not None:",
                        "    out_file.write_text(payload, encoding='utf-8')",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            real_codex.chmod(0o755)

            agy_dir = root / "agy_bin"
            agy_dir.mkdir()
            mock_agy = agy_dir / "agy"
            mock_agy.write_text(
                "\n".join(
                    [
                        f"#!{sys.executable}",
                        "import sys",
                        "args = sys.argv[1:]",
                        "prompt = args[-1]",
                        "if prompt.startswith('-'):",
                        "    sys.stderr.write('unexpected leading dash flag\\n')",
                        "    sys.exit(2)",
                        "print(prompt.splitlines()[0])",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            mock_agy.chmod(0o755)

            with mock.patch.dict(
                os.environ,
                {"PATH": f"{shim_dir}{os.pathsep}{real_dir}", "HOME": str(fake_home)},
                clear=True,
            ):
                res = run_personal_loop(
                    repo_root=repo,
                    target_file="skills/demo/SKILL.md",
                    eval_dir=eval_dir,
                    runner_vendor="codex",
                    allow_same_vendor_grader=True,
                    max_iters=2,
                )

            with mock.patch.dict(
                os.environ,
                {"PATH": f"{shim_dir}{os.pathsep}{real_dir}{os.pathsep}{agy_dir}", "HOME": str(fake_home)},
                clear=True,
            ):
                agy_out, _, _ = _run_vendor_prompt("agy", "---\nfrontmatter\n---\nhello")
                self.assertEqual(agy_out.strip(), "Instructions:")

            explicit_ch = root / "explicit_ch"
            explicit_ch.mkdir(mode=0o700)
            with mock.patch.dict(
                os.environ,
                {
                    "PATH": f"{shim_dir}{os.pathsep}{real_dir}",
                    "HOME": str(fake_home),
                    "CODEX_HOME": str(explicit_ch),
                },
                clear=True,
            ):
                _run_vendor_prompt("codex", "---\nfrontmatter\n---\nhello")

            self.assertEqual(res["kept_iters"], 1)
            self.assertEqual(stat.S_IMODE(skill_path.stat().st_mode), 0o600)
            calls = [json.loads(ln) for ln in invocations_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertGreaterEqual(len(calls), 6)
            for call in calls[:-1]:
                self.assertEqual(call["codex_home"], str(profile_dir.resolve()))
            self.assertEqual(calls[-1]["codex_home"], str(explicit_ch))
            self.assertTrue(any(c["prompt_head"].startswith("Instructions:\n---") for c in calls))


if __name__ == "__main__":
    unittest.main()
