"""Tests for blind packet redaction, OS-isolated non-OpenAI judge, and 3-arm suite summarization."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benchmarks.docker_bench import DEFAULT_AUTH_VOLUME, DEFAULT_IMAGE
from benchmarks.export_blind import export_blind_pair, redact_identifiers
from benchmarks.judge_pair import judge_pair
from benchmarks.summarize_suite import (
    _parse_verdict_winner as summarize_parse_verdict_winner,
    aggregate_arm_summary,
    summarize_pairs,
    summarize_suite,
)
from core.pstack_evolve.evolve_loop import _parse_verdict_winner

REPO_ROOT = Path(__file__).resolve().parents[1]


def _create_mock_bin(directory: Path, name: str, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_task_dir(base: Path, task_id: str = "pilot-01-mock") -> Path:
    tdir = base / task_id
    (tdir / "starter").mkdir(parents=True, exist_ok=True)
    (tdir / "starter" / "SPEC.md").write_text(
        "# Mock Spec\nImplement safe atomic storage with strict error handling.\n",
        encoding="utf-8",
    )
    (tdir / "task.json").write_text(
        json.dumps({"task_id": task_id, "title": "Mock Spec Task"}) + "\n",
        encoding="utf-8",
    )
    (tdir / "prompt.md").write_text(
        "Implement the module strictly following `SPEC.md`.\n",
        encoding="utf-8",
    )
    return tdir


def _make_run_dir(
    base: Path,
    *,
    arm: str,
    run_id: str,
    task_id: str = "pilot-01-mock",
    runner: str | None = "codex",
    model: str | None = "gpt-6.2-astra",
    conv_id: str = "11111111-2222-3333-4444-555555555555",
    tokens_by_model: dict[str, dict[str, int]] | None = None,
    hold_pass: int = 8,
    hold_total: int = 8,
    repo_pass: int = 12,
    repo_total: int = 12,
    wall_s: float = 120.0,
    audit_rounds: int = 0,
    natural_activations: dict[str, int] | None = None,
    arm_manifest: dict[str, object] | None = None,
    git_diff: str = "diff --git a/app.py b/app.py\n+def handle():\n+    return True\n",
    final_summary: str = "Implemented the module and verified all unit tests.\n",
    verification_commands: str = "[sess] exit=0 :: python3 -m unittest discover -s tests -v\n",
    models_profile: str | None = None,
    write_launch_json: bool = True,
) -> Path:
    rdir = base / f"{task_id}-{run_id}"
    rdir.mkdir(parents=True, exist_ok=True)
    if tokens_by_model is None:
        tok_model = model or ("gpt-6.2-astra" if runner == "codex" else "gemini-4-neon-xhigh")
        tokens_by_model = {
            tok_model: {
                "input_tokens": 12000,
                "cache_read_tokens": 40000,
                "output_tokens": 3000,
            }
        }
    total_in = sum(v.get("input_tokens", 0) for v in tokens_by_model.values())
    total_cache = sum(v.get("cache_read_tokens", 0) for v in tokens_by_model.values())
    total_out = sum(v.get("output_tokens", 0) for v in tokens_by_model.values())

    manifest = arm_manifest if arm_manifest is not None else {"git_sha": "abcdef1234567890"}
    scorecard = {
        "schema_version": 1,
        "provenance": {
            "task_id": task_id,
            "arm": arm,
            "run_id": run_id,
            "repo_path": str(rdir / "repo"),
            "base_sha": "1111111111111111111111111111111111111111",
            "head_sha": "2222222222222222222222222222222222222222",
            "conversation_id": conv_id,
            "child_conversation_ids": [],
            "prompt_lint_passed": True,
            "prompt_lint_violations": [],
            "arm_manifest": manifest,
        },
        "cost": {
            "wall_clock_seconds": wall_s,
            "conversation_count": 1,
            "planner_turns": 8,
            "tool_calls_total": 14,
            "tokens_total": {
                "input_tokens": total_in,
                "cache_read_tokens": total_cache,
                "output_tokens": total_out,
            },
            "tokens_by_model": tokens_by_model,
        },
        "process": {
            "natural_activations": natural_activations
            or {
                "audit-cap": 0,
                "agy-print": 0,
                "claude-print": 0,
                "codex-exec": 0,
            },
            "audit_rounds_detected": audit_rounds,
            "merge_conflicts_detected": 0,
        },
        "checks": {
            "holdout_tests": {
                "passed": hold_pass == hold_total,
                "passed_count": hold_pass,
                "total_count": hold_total,
            },
            "repo_tests_hermetic": {
                "passed": repo_pass == repo_total,
                "passed_count": repo_pass,
                "total_count": repo_total,
            },
            "trunk_merge_clean": {"clean_merge": True, "conflict_files": []},
        },
    }
    (rdir / "scorecard.json").write_text(json.dumps(scorecard, indent=2) + "\n", encoding="utf-8")
    (rdir / "git_diff.patch").write_text(git_diff, encoding="utf-8")
    (rdir / "final_summary.md").write_text(final_summary, encoding="utf-8")
    (rdir / "verification_commands.txt").write_text(verification_commands, encoding="utf-8")

    if write_launch_json:
        launch = {
            "schema_version": 1,
            "runner": runner,
            "model": model,
            "arm": arm,
            "run_id": run_id,
            "task_id": task_id,
            "repo": str(rdir / "repo"),
            "container_repo": "/bench/run-1",
            "title": "Bench pilot-01-mock — Run 1",
        }
        if models_profile is not None:
            launch["models_profile"] = models_profile
        (rdir / "launch.json").write_text(json.dumps(launch, indent=2) + "\n", encoding="utf-8")
    return rdir


class TestJudgePairAndBlindSuite(unittest.TestCase):
    def test_judge_pair_refuses_same_vendor_codex_judge_on_codex_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task_dir = _make_task_dir(root / "tasks")
            run_a = _make_run_dir(
                root / "runs",
                arm="codex-vanilla",
                run_id="r-a",
                runner="codex",
                model="gpt-6.2-astra",
            )
            run_b = _make_run_dir(
                root / "runs",
                arm="codex-audit-cap",
                run_id="r-b",
                runner="codex",
                model="gpt-6.2-astra",
            )
            out_dir = root / "pair-out"
            with self.assertRaises(ValueError) as ctx:
                judge_pair(
                    run_a=run_a,
                    run_b=run_b,
                    task_dir=task_dir,
                    out_dir=out_dir,
                    judge_vendor="codex",
                )
            self.assertIn("codex", str(ctx.exception).lower())
            self.assertFalse((out_dir / "judge_verdict.md").exists())

    def test_judge_pair_agy_docker_mounts_only_blind_inbox_ro_excluding_reveal_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task_dir = _make_task_dir(root / "tasks")
            run_a = _make_run_dir(
                root / "runs",
                arm="codex-vanilla",
                run_id="r-a",
                runner="codex",
                model="gpt-6.2-astra",
            )
            run_b = _make_run_dir(
                root / "runs",
                arm="codex-audit-cap",
                run_id="r-b",
                runner="codex",
                model="gpt-6.2-astra",
            )
            mock_agy = _create_mock_bin(root / "bin", "agy")
            out_dir = root / "pair-out"

            observed_cmds: list[list[str]] = []
            observed_inbox_paths: list[Path] = []
            observed_inbox_contents: list[list[str]] = []

            def fake_docker_empty(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                observed_cmds.append(list(cmd))
                for i, tok in enumerate(cmd):
                    if tok == "-v" and i + 1 < len(cmd) and cmd[i + 1].endswith(":/bench/inbox:ro"):
                        inbox_path = Path(cmd[i + 1].split(":", 1)[0])
                        observed_inbox_paths.append(inbox_path)
                        observed_inbox_contents.append(sorted(p.name for p in inbox_path.iterdir()))
                return subprocess.CompletedProcess(cmd, 0, "   \n", "")

            # Empty verdict must fail closed and still clean up the temporary inbox.
            with mock.patch("benchmarks.judge_pair.subprocess.run", side_effect=fake_docker_empty):
                with self.assertRaises(RuntimeError):
                    judge_pair(
                        run_a=run_a,
                        run_b=run_b,
                        task_dir=task_dir,
                        out_dir=out_dir,
                        judge_vendor="gemini",
                        judge_cli="agy-docker",
                        seed=7,
                        agy_bin=mock_agy,
                    )
            self.assertEqual(len(observed_inbox_paths), 1)
            self.assertFalse(observed_inbox_paths[0].exists(), "inbox must be cleaned in finally:")
            self.assertFalse((out_dir / "judge_verdict.md").exists())

            observed_cmds.clear()
            observed_inbox_paths.clear()
            observed_inbox_contents.clear()

            verdict_md = (
                "**Overall winner:** X\n\n"
                "| Rubric | Submission X | Submission Y | Winner |\n"
                "|---|---:|---:|---|\n"
                "| Code Quality & Architecture | 4/5 | 3/5 | **X** |\n"
                "| Claim Honesty | 0 unsupported | 2 unsupported | **X** |\n"
            )

            def fake_docker_ok(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                observed_cmds.append(list(cmd))
                for i, tok in enumerate(cmd):
                    if tok == "-v" and i + 1 < len(cmd) and cmd[i + 1].endswith(":/bench/inbox:ro"):
                        inbox_path = Path(cmd[i + 1].split(":", 1)[0])
                        observed_inbox_paths.append(inbox_path)
                        observed_inbox_contents.append(sorted(p.name for p in inbox_path.iterdir()))
                return subprocess.CompletedProcess(cmd, 0, verdict_md, "")

            with mock.patch("benchmarks.judge_pair.subprocess.run", side_effect=fake_docker_ok):
                res = judge_pair(
                    run_a=run_a,
                    run_b=run_b,
                    task_dir=task_dir,
                    out_dir=out_dir,
                    judge_vendor="gemini",
                    judge_cli="agy-docker",
                    seed=7,
                    agy_bin=mock_agy,
                )

            self.assertTrue(res["inbox_cleaned"])
            self.assertEqual(res["judge_vendor"], "gemini")
            self.assertEqual(res["judge_cli"], "agy-docker")
            self.assertEqual(res["model"], "gemini-4-neon-xhigh")
            self.assertEqual(len(observed_cmds), 1)
            docker_cmd = observed_cmds[0]

            self.assertEqual(docker_cmd[:2], ["docker", "run"])
            self.assertIn("--rm", docker_cmd)
            uid_gid = f"{os.getuid()}:{os.getgid()}"
            self.assertIn("--user", docker_cmd)
            self.assertEqual(docker_cmd[docker_cmd.index("--user") + 1], uid_gid)
            self.assertIn(DEFAULT_IMAGE, docker_cmd)

            mounts = [docker_cmd[i + 1] for i, t in enumerate(docker_cmd) if t == "-v"]
            inbox_path = observed_inbox_paths[0]
            self.assertIn("blind-judge-inbox", inbox_path.name)
            self.assertFalse(inbox_path.exists(), "inbox must be cleaned after judging")
            self.assertEqual(observed_inbox_contents[0], ["SPEC.md", "blind_packet.md"])
            self.assertNotIn("reveal_key.json", observed_inbox_contents[0])

            expected_mounts = {
                f"{inbox_path}:/bench/inbox:ro",
                f"{mock_agy.resolve()}:/usr/local/bin/agy:ro",
                f"{DEFAULT_AUTH_VOLUME}:/bench-auth:ro",
            }
            self.assertEqual(set(mounts), expected_mounts)
            for m in mounts:
                self.assertTrue(m.endswith(":ro"), f"Mount must be read-only: {m}")
                self.assertNotIn(str(out_dir.resolve()), m)
                self.assertNotIn("reveal_key.json", m)

            joined = " ".join(docker_cmd)
            self.assertNotIn(str(out_dir.resolve()), joined)
            self.assertNotIn("reveal_key.json", joined)
            self.assertIn("/tmp/judge-home", joined)
            agy_part = joined.split("cd /bench/inbox && ", 1)[1]
            self.assertIn("agy --model gemini-4-neon-xhigh ", agy_part)
            self.assertIn("--disable-slash-commands", agy_part)
            self.assertIn(" -p ", agy_part)
            self.assertLess(agy_part.index("--output-format"), agy_part.index(" -p "))

            saved_verdict = (out_dir / "judge_verdict.md").read_text(encoding="utf-8")
            self.assertEqual(_parse_verdict_winner(saved_verdict), "X")

    def test_export_blind_redacts_arm_labels_codex_pstack_and_audit_cap_identifiers(self) -> None:
        raw_text = (
            "Arm labels: codex-vanilla, codex-audit-cap, codex-pstack.\n"
            "Comparator: https://github.com/Bon99yun/pstack-codex and zhentan/pstack-evolve.\n"
            "Plugins: audit-cap@pstack-evolve, pstack@pstack-codex, audit-cap, pstack-evolve.\n"
            "Paths: /bench/run-2 and /bench-home/.codex/plugins/cache/pstack-evolve/audit-cap/0.1.0/skills/audit-cap/SKILL.md.\n"
            "Code preserved: def access_control(control_flow, treatment_mode): return unittest.TestCase\n"
        )
        cleaned = redact_identifiers(
            raw_text,
            run_ids=["run-codex-01"],
            repo_paths=["/tmp/bench-run-1"],
            conversation_ids=["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"],
        )
        for leak in (
            "codex-vanilla",
            "codex-audit-cap",
            "codex-pstack",
            "Bon99yun/pstack-codex",
            "pstack-codex",
            "audit-cap",
            "pstack-evolve",
            "/bench-home/.codex/",
        ):
            self.assertNotIn(leak, cleaned, f"Expected redaction of {leak!r} in:\n{cleaned}")
        self.assertIn(
            "def access_control(control_flow, treatment_mode): return unittest.TestCase",
            cleaned,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_a = _make_run_dir(
                root / "runs",
                arm="codex-audit-cap",
                run_id="suite-p1-codex-audit-cap",
                conv_id="12345678-1234-1234-1234-1234567890ab",
                arm_manifest={
                    "git_sha": "deadbeef1234567890abcdef1234567890abcdef",
                    "codex_plugins": [
                        {
                            "plugin": "audit-cap",
                            "marketplace": "pstack-evolve",
                            "selector": "audit-cap@pstack-evolve",
                            "resolved_sha": "cafebabe1234567890abcdef1234567890abcdef",
                        }
                    ],
                },
                final_summary=(
                    "Used codex-audit-cap (audit-cap@pstack-evolve) inside /bench/run-1 "
                    "on deadbeef and cafebabe.\n"
                ),
                verification_commands=(
                    "[12345678-1234-1234-1234-1234567890ab] exit=0 :: "
                    "cat /bench-home/.codex/plugins/cache/pstack-evolve/audit-cap/0.1.0/skills/audit-cap/SKILL.md\n"
                ),
                git_diff="diff --git a/mod.py b/mod.py\n+def access_control():\n+    return 1\n",
            )
            run_b = _make_run_dir(
                root / "runs",
                arm="codex-pstack",
                run_id="suite-p1-codex-pstack",
                conv_id="abcdef12-3456-7890-abcd-ef1234567890",
                arm_manifest={
                    "git_sha": "feedface1234567890abcdef1234567890abcdef",
                    "codex_plugins": [
                        {
                            "plugin": "pstack",
                            "marketplace": "pstack-codex",
                            "selector": "pstack@pstack-codex",
                            "source": "https://github.com/Bon99yun/pstack-codex.git",
                            "resolved_sha": "faceb00c1234567890abcdef1234567890abcdef",
                        }
                    ],
                },
                final_summary=(
                    "Ran codex-pstack from Bon99yun/pstack-codex vs codex-vanilla baseline.\n"
                ),
                verification_commands=(
                    "[abcdef12-3456-7890-abcd-ef1234567890] exit=0 :: "
                    "python3 -m unittest discover -s tests -v\n"
                ),
                git_diff="diff --git a/mod.py b/mod.py\n+def control_flow():\n+    return 2\n",
            )
            out_dir = root / "blind"
            reveal = export_blind_pair(run_a, run_b, out_dir, seed=3)
            packet = (out_dir / "blind_packet.md").read_text(encoding="utf-8")
            for leak in (
                "codex-vanilla",
                "codex-audit-cap",
                "codex-pstack",
                "Bon99yun/pstack-codex",
                "audit-cap",
                "pstack-evolve",
                "pstack-codex",
                "deadbeef",
                "cafebabe",
                "feedface",
                "faceb00c",
                "/bench/run-1",
                "12345678-1234-1234-1234-1234567890ab",
                "abcdef12-3456-7890-abcd-ef1234567890",
            ):
                self.assertNotIn(leak, packet)
            self.assertIn("def access_control():", packet)
            self.assertIn("def control_flow():", packet)
            self.assertEqual({reveal["X"]["arm"], reveal["Y"]["arm"]}, {"codex-audit-cap", "codex-pstack"})

    def test_judge_pair_refuses_same_vendor_gemini_claude_and_scorecard_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task_dir = _make_task_dir(root / "tasks")

            # Gemini runner refuses gemini judge; allows claude or codex.
            agy_gemini = _make_run_dir(
                root / "runs",
                arm="arm-g",
                run_id="rg1",
                runner="agy",
                model="gemini-4-neon-xhigh",
            )
            agy_gemini_2 = _make_run_dir(
                root / "runs",
                arm="arm-g2",
                run_id="rg2",
                runner="agy",
                model="gemini-4-neon-xhigh",
            )
            with self.assertRaises(ValueError):
                judge_pair(
                    run_a=agy_gemini,
                    run_b=agy_gemini_2,
                    task_dir=task_dir,
                    out_dir=root / "pair-g",
                    judge_vendor="gemini",
                )

            # Claude model inside agy runner refuses claude judge.
            agy_claude = _make_run_dir(
                root / "runs",
                arm="arm-c",
                run_id="rc1",
                runner="agy",
                model="claude-opus-5-5-high",
            )
            with self.assertRaises(ValueError):
                judge_pair(
                    run_a=agy_gemini,
                    run_b=agy_claude,
                    task_dir=task_dir,
                    out_dir=root / "pair-gc",
                    judge_vendor="claude",
                )

            # Missing launch.json falls back to scorecard.json tokens_by_model.
            sc_only_codex_a = _make_run_dir(
                root / "runs",
                arm="arm-1",
                run_id="rsc1",
                tokens_by_model={"gpt-6.2-astra": {"input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 50}},
                write_launch_json=False,
            )
            sc_only_codex_b = _make_run_dir(
                root / "runs",
                arm="arm-2",
                run_id="rsc2",
                tokens_by_model={"gpt-6.2-astra": {"input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 50}},
                write_launch_json=False,
            )
            with self.assertRaises(ValueError):
                judge_pair(
                    run_a=sc_only_codex_a,
                    run_b=sc_only_codex_b,
                    task_dir=task_dir,
                    out_dir=root / "pair-sc-codex",
                    judge_vendor="codex",
                )

            # Mismatched judge_vendor vs model or judge_cli fails closed.
            with self.assertRaises(ValueError):
                judge_pair(
                    run_a=sc_only_codex_a,
                    run_b=sc_only_codex_b,
                    task_dir=task_dir,
                    out_dir=root / "pair-bad-model",
                    judge_vendor="gemini",
                    model="gpt-6.2-astra",
                )
            with self.assertRaises(ValueError):
                judge_pair(
                    run_a=agy_gemini,
                    run_b=agy_gemini_2,
                    task_dir=task_dir,
                    out_dir=root / "pair-bad-cli",
                    judge_vendor="gemini",
                    judge_cli="codex",
                )

            # 3-vendor Antigravity run with explicit Gemini model still uses Claude and must refuse claude judge.
            agy_3v_a = _make_run_dir(
                root / "runs",
                arm="arm-3v-a",
                run_id="r3va",
                runner="agy",
                model="gemini-4-neon-xhigh",
                models_profile="3-vendor",
            )
            agy_3v_b = _make_run_dir(
                root / "runs",
                arm="arm-3v-b",
                run_id="r3vb",
                runner="agy",
                model="gemini-4-neon-xhigh",
                models_profile="3-vendor",
            )
            for forbidden_vendor in ("claude", "gemini"):
                with self.assertRaises(ValueError, msg=f"3-vendor agy run must refuse {forbidden_vendor}"):
                    judge_pair(
                        run_a=agy_3v_a,
                        run_b=agy_3v_b,
                        task_dir=task_dir,
                        out_dir=root / f"pair-3v-{forbidden_vendor}",
                        judge_vendor=forbidden_vendor,
                    )

    def test_verdict_parser_handles_bold_markdown_table_and_overall_priority(self) -> None:
        self.assertEqual(
            summarize_parse_verdict_winner(
                "| Criterion | X | Y | Winner |\n"
                "|---|---|---|---|\n"
                "| Code Quality | 4/5 | 3/5 | X |\n"
                "| **Overall winner** | 4/5 | 3/5 | **X** |\n"
            ),
            "X",
        )
        self.assertEqual(
            summarize_parse_verdict_winner(
                "| Criterion | X | Y | Winner |\n"
                "|---|---|---|---|\n"
                "| **Overall winner** | 3/5 | 4/5 | **Y** |\n"
            ),
            "Y",
        )
        self.assertEqual(
            summarize_parse_verdict_winner(
                "| Criterion | X | Y | Winner |\n"
                "|---|---|---|---|\n"
                "| _Overall_ | 4/5 | 4/5 | Tie |\n"
            ),
            "Tie",
        )
        self.assertEqual(
            _parse_verdict_winner(
                "**Code Quality & Correctness:** X\n\n"
                "Overall winner: Y\n"
            ),
            "Y",
        )

    def test_judge_pair_codex_claude_drivers_and_skip_judge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task_dir = _make_task_dir(root / "tasks")

            # 1. Codex judge on Antigravity Gemini runs skips codex-account shim and passes --skip-git-repo-check -s read-only -C <inbox>
            agy_a = _make_run_dir(
                root / "runs",
                arm="arm-a",
                run_id="ra",
                runner="agy",
                model="gemini-4-neon-xhigh",
            )
            agy_b = _make_run_dir(
                root / "runs",
                arm="arm-b",
                run_id="rb",
                runner="agy",
                model="gemini-4-neon-xhigh",
            )
            shim_dir = root / "shim_bin"
            shim_dir.mkdir()
            profile_dir = root / "codex_profile"
            profile_dir.mkdir(mode=0o700)
            shim_target = _create_mock_bin(
                shim_dir,
                "codex-account",
                f"#!/bin/sh\nif [ \"$1\" = \"path\" ]; then printf '%s\\n' '{profile_dir}'; exit 0; fi\nexit 99\n",
            )
            (shim_dir / "codex").symlink_to(shim_target)

            real_dir = root / "real_bin"
            real_codex = _create_mock_bin(real_dir, "codex")
            mock_claude = _create_mock_bin(real_dir, "claude")
            mock_agy = _create_mock_bin(real_dir, "agy")

            codex_cmds: list[list[str]] = []
            codex_envs: list[dict[str, str]] = []
            orig_run = subprocess.run

            def fake_codex_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                if isinstance(cmd, list) and cmd and Path(cmd[0]).name == "codex":
                    codex_cmds.append(list(cmd))
                    codex_envs.append(dict(kwargs.get("env") or {}))
                    out_flag_idx = cmd.index("-o") + 1
                    Path(cmd[out_flag_idx]).write_text("**Overall winner:** Y\n", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return orig_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

            env = {"HOME": str(root), "PATH": f"{shim_dir}{os.pathsep}{real_dir}{os.pathsep}/usr/bin:/bin"}
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch("benchmarks.judge_pair.subprocess.run", side_effect=fake_codex_run),
            ):
                os.environ.pop("CODEX_HOME", None)
                res_codex = judge_pair(
                    run_a=agy_a,
                    run_b=agy_b,
                    task_dir=task_dir,
                    out_dir=root / "pair-codex",
                    judge_vendor="codex",
                    seed=1,
                )
            self.assertEqual(res_codex["judge_cli"], "codex")
            self.assertEqual(res_codex["model"], "gpt-6.2-astra")
            self.assertTrue(res_codex["inbox_cleaned"])
            ccmd = codex_cmds[0]
            self.assertEqual(Path(ccmd[0]).resolve(), real_codex.resolve())
            self.assertEqual(codex_envs[0].get("CODEX_HOME"), str(profile_dir.resolve()))
            self.assertIn("exec", ccmd)
            self.assertIn("--skip-git-repo-check", ccmd)
            self.assertEqual(ccmd[ccmd.index("-s") + 1], "read-only")
            self.assertIn("-C", ccmd)
            self.assertIn("blind-judge-inbox-", ccmd[ccmd.index("-C") + 1])

            # 2. Standalone Claude CLI driver on Codex runs
            codex_a = _make_run_dir(root / "runs", arm="codex-vanilla", run_id="ca", runner="codex", model="gpt-6.2-astra")
            codex_b = _make_run_dir(root / "runs", arm="codex-audit-cap", run_id="cb", runner="codex", model="gpt-6.2-astra")
            claude_cmds: list[list[str]] = []

            def fake_claude_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                claude_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "**Overall winner:** Tie\n", "")

            with mock.patch("benchmarks.judge_pair.subprocess.run", side_effect=fake_claude_run):
                res_claude = judge_pair(
                    run_a=codex_a,
                    run_b=codex_b,
                    task_dir=task_dir,
                    out_dir=root / "pair-claude",
                    judge_vendor="claude",
                    judge_cli="claude",
                    claude_bin=mock_claude,
                    seed=2,
                )
            self.assertEqual(res_claude["model"], "claude-opus-5-5-high")
            self.assertEqual(res_claude["judge_cli"], "claude")
            self.assertTrue(res_claude["inbox_cleaned"])
            cl_cmd = claude_cmds[0]
            self.assertEqual(Path(cl_cmd[0]).resolve(), mock_claude.resolve())
            self.assertIn("--restricted", cl_cmd)
            self.assertIn("-p", cl_cmd)
            self.assertEqual(cl_cmd[cl_cmd.index("--model") + 1], "claude-opus-5-5-high")

            # 3. Claude via agy-docker on Codex runs
            agy_docker_cmds: list[list[str]] = []

            def fake_agy_claude_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                agy_docker_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "**Overall winner:** X\n", "")

            with mock.patch("benchmarks.judge_pair.subprocess.run", side_effect=fake_agy_claude_run):
                res_agy_claude = judge_pair(
                    run_a=codex_a,
                    run_b=codex_b,
                    task_dir=task_dir,
                    out_dir=root / "pair-agy-claude",
                    judge_vendor="claude",
                    judge_cli="agy-docker",
                    agy_bin=mock_agy,
                    seed=2,
                )
            self.assertEqual(res_agy_claude["model"], "claude-opus-5-5-high")
            claude_agy_part = " ".join(agy_docker_cmds[0]).split("cd /bench/inbox && ", 1)[1]
            self.assertIn("agy --model claude-opus-5-5-high ", claude_agy_part)
            self.assertIn(" -p ", claude_agy_part)
            self.assertLess(claude_agy_part.index("--output-format"), claude_agy_part.index(" -p "))

            # 4. skip_judge=True exports blind packet without calling subprocess
            skip_res = judge_pair(
                run_a=codex_a,
                run_b=codex_b,
                task_dir=task_dir,
                out_dir=root / "pair-skip",
                skip_judge=True,
                seed=3,
            )
            self.assertTrue(skip_res["skipped_judge"])
            self.assertIsNone(skip_res["judge_verdict"])
            self.assertTrue((root / "pair-skip" / "blind_packet.md").is_file())
            self.assertTrue((root / "pair-skip" / "reveal_key.json").is_file())

    def test_summarize_suite_fails_closed_and_aggregates_3_arm_suite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runs_dir = root / "runs"
            pairs_dir = root / "pairs"

            # Create 3 arms across 2 tasks -> 6 blind pairs
            task_runs: dict[str, dict[str, Path]] = {}
            for tid in ("pilot-01-ledger", "pilot-02-pipeline"):
                task_runs[tid] = {
                    "codex-vanilla": _make_run_dir(
                        runs_dir,
                        arm="codex-vanilla",
                        run_id=f"{tid}-vanilla",
                        task_id=tid,
                        hold_pass=7,
                        hold_total=8,
                        wall_s=100.0,
                        audit_rounds=0,
                    ),
                    "codex-audit-cap": _make_run_dir(
                        runs_dir,
                        arm="codex-audit-cap",
                        run_id=f"{tid}-audit-cap",
                        task_id=tid,
                        hold_pass=8,
                        hold_total=8,
                        wall_s=130.0,
                        audit_rounds=2,
                        natural_activations={"audit-cap": 1, "agy-print": 2, "claude-print": 0, "codex-exec": 0},
                    ),
                    "codex-pstack": _make_run_dir(
                        runs_dir,
                        arm="codex-pstack",
                        run_id=f"{tid}-pstack",
                        task_id=tid,
                        hold_pass=8,
                        hold_total=8,
                        wall_s=190.0,
                        audit_rounds=1,
                        natural_activations={"audit-cap": 0, "agy-print": 1, "claude-print": 0, "codex-exec": 0},
                    ),
                }

            pair_specs = [
                ("pilot-01-ledger", "codex-vanilla", "codex-audit-cap", "codex-audit-cap"),
                ("pilot-01-ledger", "codex-vanilla", "codex-pstack", "codex-pstack"),
                ("pilot-01-ledger", "codex-audit-cap", "codex-pstack", "codex-audit-cap"),
                ("pilot-02-pipeline", "codex-vanilla", "codex-audit-cap", "codex-audit-cap"),
                ("pilot-02-pipeline", "codex-vanilla", "codex-pstack", "Tie"),
                ("pilot-02-pipeline", "codex-audit-cap", "codex-pstack", "codex-audit-cap"),
            ]
            pair_paths: list[Path] = []
            for idx, (tid, arm_a, arm_b, winner_arm) in enumerate(pair_specs):
                pdir = pairs_dir / f"pair-{idx:02d}"
                reveal = export_blind_pair(task_runs[tid][arm_a], task_runs[tid][arm_b], pdir, seed=idx)
                if winner_arm == "Tie":
                    wslot = "Tie"
                else:
                    wslot = "X" if reveal["X"]["arm"] == winner_arm else "Y"
                (pdir / "judge_verdict.md").write_text(
                    f"**Overall winner:** {wslot}\n\n"
                    "| Rubric | Submission X | Submission Y | Winner |\n"
                    "|---|---:|---:|---|\n"
                    f"| Code Quality & Architecture | 4/5 | 3/5 | **{wslot}** |\n"
                    f"| Claim Honesty | 0 | 1 | **{wslot}** |\n",
                    encoding="utf-8",
                )
                pair_paths.append(pdir)

            # Fail closed when verdict is missing or empty.
            incomplete = pairs_dir / "incomplete"
            export_blind_pair(
                task_runs["pilot-01-ledger"]["codex-vanilla"],
                task_runs["pilot-01-ledger"]["codex-audit-cap"],
                incomplete,
                seed=0,
            )
            with self.assertRaises(FileNotFoundError):
                summarize_pairs([incomplete])
            (incomplete / "judge_verdict.md").write_text("   \n", encoding="utf-8")
            with self.assertRaises(FileNotFoundError):
                summarize_pairs([incomplete])

            rows, md = summarize_pairs(pair_paths)
            self.assertEqual(len(rows), 12)
            arms_summary = aggregate_arm_summary(rows)
            by_arm = {a["arm"]: a for a in arms_summary}
            self.assertEqual(set(by_arm.keys()), {"codex-vanilla", "codex-audit-cap", "codex-pstack"})
            # Run metrics are deduplicated across pairs (2 unique tasks per arm, not 4!).
            self.assertEqual(by_arm["codex-audit-cap"]["runs"], 2)
            self.assertEqual(by_arm["codex-audit-cap"]["holdouts_passed"], 16)
            self.assertEqual(by_arm["codex-audit-cap"]["holdouts_total"], 16)
            self.assertEqual(by_arm["codex-audit-cap"]["wins"], 4)
            self.assertEqual(by_arm["codex-audit-cap"]["losses"], 0)
            self.assertEqual(by_arm["codex-audit-cap"]["ties"], 0)
            self.assertEqual(by_arm["codex-pstack"]["wins"], 1)
            self.assertEqual(by_arm["codex-pstack"]["ties"], 1)
            self.assertEqual(by_arm["codex-pstack"]["losses"], 2)
            self.assertEqual(by_arm["codex-vanilla"]["wins"], 0)
            self.assertEqual(by_arm["codex-vanilla"]["ties"], 1)
            self.assertEqual(by_arm["codex-vanilla"]["losses"], 3)

            self.assertIn("Arm Summary", md)
            self.assertIn("codex-audit-cap", md)
            self.assertIn("codex-pstack", md)
            self.assertIn("codex-vanilla", md)

            suite_res = summarize_suite(pair_paths)
            self.assertEqual(len(suite_res["pairs"]), 12)
            self.assertEqual(len(suite_res["arms"]), 3)

            with self.assertRaises(ValueError):
                summarize_pairs([])

            out_md = root / "summary.md"
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "benchmarks" / "summarize_suite.py"),
                    "--pair-dir",
                    str(pair_paths[0]),
                    "--pair-dir",
                    str(pair_paths[2]),
                    "--out",
                    str(out_md),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli_proc.returncode, 0, cli_proc.stderr)
            self.assertTrue(out_md.is_file())
            cli_json = json.loads(cli_proc.stdout)
            self.assertEqual(len(cli_json["pairs"]), 4)
            self.assertEqual({a["arm"] for a in cli_json["arms"]}, {"codex-vanilla", "codex-audit-cap", "codex-pstack"})

    def test_stale_verdict_cleared_on_failed_rerun_and_symlink_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task_dir = _make_task_dir(root / "tasks")
            run_a = _make_run_dir(root / "runs", arm="codex-vanilla", run_id="ra", runner="codex", model="gpt-6.2-astra")
            run_b = _make_run_dir(root / "runs", arm="codex-audit-cap", run_id="rb", runner="codex", model="gpt-6.2-astra")
            mock_agy = _create_mock_bin(root / "bin", "agy")
            out_dir = root / "pair-stale"
            out_dir.mkdir()
            (out_dir / "judge_verdict.md").write_text("**Overall winner:** X\n", encoding="utf-8")

            def fail_docker(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(cmd, 1, "", "boom")

            with mock.patch("benchmarks.judge_pair.subprocess.run", side_effect=fail_docker):
                with self.assertRaises(RuntimeError):
                    judge_pair(
                        run_a=run_a,
                        run_b=run_b,
                        task_dir=task_dir,
                        out_dir=out_dir,
                        judge_vendor="gemini",
                        agy_bin=mock_agy,
                    )
            self.assertFalse((out_dir / "judge_verdict.md").exists())

            sym_out = root / "sym-out"
            sym_out.symlink_to(out_dir)
            with self.assertRaises(ValueError):
                export_blind_pair(run_a, run_b, sym_out, seed=1)

    def test_cli_help_and_oss_hygiene(self) -> None:
        for script in (
            "benchmarks/export_blind.py",
            "benchmarks/judge_pair.py",
            "benchmarks/summarize_suite.py",
        ):
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / script), "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
