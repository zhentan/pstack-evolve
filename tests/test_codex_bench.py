"""Tests for multi-harness Docker benchmark runner (--runner agy|codex) and Codex rollout scorer."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benchmarks.docker_bench import (
    DEFAULT_AUTH_VOLUME,
    DEFAULT_IMAGE,
    _materialize_marketplace_source,
    _stage_one_codex_plugin_into,
    resolve_tasks_dir,
    run_docker_arm,
    run_suite,
)
from benchmarks.lib.common import copy_tree_nofollow, resolve_task_dir
from benchmarks.score_run import _classify_audit_cmd, parse_codex_rollout_metrics, score_run

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_mock_bin(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _find_real_codex_bin() -> str | None:
    path_env = os.environ.get("PATH", "")
    for directory in path_env.split(os.pathsep) if path_env else []:
        if not directory:
            continue
        hit = shutil.which("codex", path=directory)
        if not hit:
            continue
        try:
            resolved = Path(hit).resolve()
        except OSError:
            continue
        if resolved.is_file() and resolved.name != "codex-account":
            return str(resolved)
    return None


def _create_mock_task(tasks_root: Path, task_id: str = "pilot-00-mock") -> Path:
    task_dir = tasks_root / task_id
    starter = task_dir / "starter"
    (starter / "tests").mkdir(parents=True, exist_ok=True)
    (task_dir / "holdout").mkdir(parents=True, exist_ok=True)

    (starter / "SPEC.md").write_text("# Mock Spec\nImplement add(a, b) returning a + b.\n", encoding="utf-8")
    (starter / "mod.py").write_text("def add(a: int, b: int) -> int:\n    return 0\n", encoding="utf-8")
    (starter / "tests" / "test_mod.py").write_text(
        "import unittest\n"
        "from mod import add\n\n"
        "class TestMod(unittest.TestCase):\n"
        "    def test_zero(self) -> None:\n"
        "        self.assertIsInstance(add(0, 0), int)\n",
        encoding="utf-8",
    )
    (task_dir / "holdout" / "test_holdout.py").write_text(
        "import sys\n"
        "import unittest\n"
        "from pathlib import Path\n\n"
        "class TestHoldout(unittest.TestCase):\n"
        "    def test_add(self) -> None:\n"
        "        sys.path.insert(0, str(Path.cwd()))\n"
        "        import mod\n"
        "        self.assertEqual(mod.add(2, 3), 5)\n",
        encoding="utf-8",
    )
    (task_dir / "prompt.md").write_text(
        "Implement `add` in `{{REPO_PATH}}` strictly following `{{SPEC_PATH}}`.\n",
        encoding="utf-8",
    )
    (task_dir / "task.json").write_text(
        json.dumps(
            {
                "task_id": task_id,
                "title": "Mock Add Task",
                "test_cmd": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
                "holdout_cmd": [
                    "{python}",
                    "-m",
                    "unittest",
                    "discover",
                    "-s",
                    "{task_dir}/holdout",
                    "-t",
                    "{task_dir}/holdout",
                    "-v",
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (task_dir / "init_repo.py").write_text(
        "#!/usr/bin/env python3\n"
        "import argparse, json, shutil, subprocess\n"
        "from pathlib import Path\n"
        "TASK_DIR = Path(__file__).resolve().parent\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--dest', type=Path, required=True)\n"
        "args = p.parse_args()\n"
        "shutil.copytree(TASK_DIR / 'starter', args.dest)\n"
        "def git(*a):\n"
        "    return subprocess.run(['git', '-C', str(args.dest), *a], capture_output=True, text=True, check=True).stdout.strip()\n"
        "git('init', '-b', 'main')\n"
        "git('config', 'user.email', 'bench@example.test')\n"
        "git('config', 'user.name', 'Bench')\n"
        "git('add', '.')\n"
        "git('commit', '-m', 'init')\n"
        "print(json.dumps({'dest': str(args.dest.resolve()), 'base_sha': git('rev-parse', 'HEAD')}))\n",
        encoding="utf-8",
    )
    return task_dir


class TestCodexBench(unittest.TestCase):
    def test_codex_runner_dry_run_stages_plugins_network_sandbox_umask_and_no_bypass_flags(
        self,
    ) -> None:
        self.assertTrue(DEFAULT_IMAGE)
        self.assertTrue(DEFAULT_AUTH_VOLUME)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            _create_mock_task(tasks_root, "pilot-00-mock")
            bin_dir = root / "bin"
            mock_codex = _create_mock_bin(bin_dir, "codex")
            mock_agy = _create_mock_bin(bin_dir, "agy")

            fake_codex_dir = root / "host_codex"
            fake_codex_dir.mkdir(mode=0o700)
            (fake_codex_dir / "auth.json").write_text('{"access_token": "secret-tok"}\n', encoding="utf-8")

            out_dir = root / "out"
            out_dir.mkdir(parents=True)
            # Pre-seed a stray auth.json inside out_dir to prove credential scrubbing removes it.
            (out_dir / "auth.json").write_text('{"leaked": true}\n', encoding="utf-8")

            meta = run_docker_arm(
                runner="codex",
                task_dir=Path("pilot-00-mock"),
                tasks_dir=tasks_root,
                arm_label="arm-a",
                run_id="run-01",
                out_dir=out_dir,
                title="Bench pilot-00-mock — Run 1",
                model="gpt-6.2-astra",
                codex_plugin_dirs=[REPO_ROOT / "plugins" / "audit-cap"],
                agy_bin=mock_agy,
                codex_bin=mock_codex,
                host_codex_dir=fake_codex_dir,
                container_umask="0002",
                dry_run=True,
            )

            self.assertEqual(meta["runner"], "codex")
            self.assertEqual(meta["arm"], "arm-a")
            self.assertEqual(meta["run_id"], "run-01")
            self.assertEqual(meta["task"], "pilot-00-mock")
            self.assertEqual(meta["model"], "gpt-6.2-astra")
            self.assertEqual(meta["container_umask"], "0002")

            launch_json = json.loads((out_dir / "launch.json").read_text(encoding="utf-8"))
            self.assertEqual(launch_json["runner"], "codex")
            self.assertEqual(launch_json["title"], "Bench pilot-00-mock — Run 1")

            docker_cmd = meta["docker_cmd"]
            cmd_joined = " ".join(docker_cmd)
            self.assertIn("umask 0002", cmd_joined)
            self.assertIn("-s workspace-write", cmd_joined)
            self.assertIn("codex exec --json", cmd_joined)
            self.assertIn(f"{mock_agy.resolve()}:/usr/local/bin/agy:ro", docker_cmd)
            self.assertIn(f"{DEFAULT_AUTH_VOLUME}:/auth-src:ro", docker_cmd)
            self.assertIn(f"{mock_codex.resolve()}:/usr/local/bin/codex:ro", docker_cmd)

            forbidden_bypass = "--dangerously-" + "bypass-approvals-and-sandbox"
            forbidden_skip = "--dangerously-" + "skip-permissions"
            self.assertNotIn(forbidden_bypass, cmd_joined)
            self.assertNotIn(forbidden_skip, cmd_joined)

            staged_dir = out_dir / "staged_codex"
            cfg_path = staged_dir / "config.toml"
            self.assertTrue(cfg_path.is_file())
            cfg_text = cfg_path.read_text(encoding="utf-8")
            self.assertIn("[sandbox_workspace_write]", cfg_text)
            self.assertIn("network_access = true", cfg_text)
            self.assertIn('[plugins."audit-cap@pstack-evolve"]', cfg_text)
            self.assertIn("enabled = true", cfg_text)

            cached_skills = list(
                (staged_dir / "plugins" / "cache" / "pstack-evolve" / "audit-cap").glob(
                    "*/skills/audit-cap/SKILL.md"
                )
            )
            self.assertEqual(len(cached_skills), 1)

            # auth.json must never remain anywhere inside out_dir.
            self.assertEqual(list(out_dir.rglob("auth.json")), [])

            # Arm-blind title guard rejects any arm-identifying tokens.
            for bad_title in (
                "codex-vanilla run 1",
                "codex-audit-cap run 1",
                "codex-pstack run 1",
                "Bench control run 1",
                "Bench treatment run 1",
                "Bench v2 run 1",
                "Bench audit-cap run 1",
                "Bench pstack run 1",
            ):
                with self.assertRaises(ValueError, msg=f"Should reject title: {bad_title!r}"):
                    run_docker_arm(
                        runner="codex",
                        task_dir=Path("pilot-00-mock"),
                        tasks_dir=tasks_root,
                        arm_label="arm-a",
                        run_id="run-bad",
                        out_dir=root / "out_bad",
                        title=bad_title,
                        model="gpt-6.2-astra",
                        agy_bin=mock_agy,
                        codex_bin=mock_codex,
                        host_codex_dir=fake_codex_dir,
                        dry_run=True,
                    )

    def test_codex_marketplace_plugin_staging_pins_external_arm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            _create_mock_task(tasks_root, "pilot-00-mock")
            bin_dir = root / "bin"
            mock_codex = _create_mock_bin(bin_dir, "codex")
            mock_agy = _create_mock_bin(bin_dir, "agy")

            # Build a mock external marketplace repo (simulating Bon99yun/pstack-codex) with 2 commits.
            ext_repo = root / "ext_pstack_codex"
            plug_dir = ext_repo / "plugins" / "pstack"
            (ext_repo / ".agents" / "plugins").mkdir(parents=True)
            (plug_dir / ".codex-plugin").mkdir(parents=True)
            (plug_dir / "skills" / "poteto-mode").mkdir(parents=True)
            (ext_repo / ".agents" / "plugins" / "marketplace.json").write_text(
                json.dumps(
                    {
                        "name": "pstack-codex",
                        "plugins": [
                            {
                                "name": "pstack",
                                "source": {"source": "local", "path": "./plugins/pstack"},
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (plug_dir / ".codex-plugin" / "plugin.json").write_text(
                json.dumps(
                    {
                        "name": "pstack",
                        "version": "0.2.0",
                        "description": "External mock comparator",
                        "skills": "./skills/",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            skill_md = plug_dir / "skills" / "poteto-mode" / "SKILL.md"
            skill_md.write_text("---\nname: poteto-mode\ndescription: v1\n---\nPINNED_SHA1_MARKER\n", encoding="utf-8")

            _git(ext_repo, "init", "-b", "main")
            _git(ext_repo, "config", "user.email", "ext@example.test")
            _git(ext_repo, "config", "user.name", "Ext")
            _git(ext_repo, "add", ".")
            _git(ext_repo, "commit", "-m", "v1 pinned")
            sha1 = _git(ext_repo, "rev-parse", "HEAD")

            skill_md.write_text("---\nname: poteto-mode\ndescription: v2\n---\nUNPINNED_HEAD_DRIFT\n", encoding="utf-8")
            _git(ext_repo, "add", ".")
            _git(ext_repo, "commit", "-m", "v2 unpinned")
            sha2 = _git(ext_repo, "rev-parse", "HEAD")
            self.assertNotEqual(sha1, sha2)

            out_dir = root / "out_ext"
            ext_meta = run_docker_arm(
                runner="codex",
                task_dir=Path("pilot-00-mock"),
                tasks_dir=tasks_root,
                arm_label="arm-ext",
                run_id="run-ext-01",
                out_dir=out_dir,
                title="Bench pilot-00-mock — Run 2",
                model="gpt-6.2-astra",
                codex_marketplace_plugins=[f"{ext_repo}@{sha1}@pstack"],
                agy_bin=mock_agy,
                codex_bin=mock_codex,
                dry_run=True,
            )

            staged_dir = out_dir / "staged_codex"
            cached_skill = (
                staged_dir / "plugins" / "cache" / "pstack-codex" / "pstack" / "0.2.0" / "skills" / "poteto-mode" / "SKILL.md"
            )
            self.assertTrue(cached_skill.is_file())
            skill_text = cached_skill.read_text(encoding="utf-8")
            self.assertIn("PINNED_SHA1_MARKER", skill_text)
            self.assertNotIn("UNPINNED_HEAD_DRIFT", skill_text)

            cfg_text = (staged_dir / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[marketplaces.pstack-codex]", cfg_text)
            self.assertIn('source = "/bench-home/.codex/plugins/marketplaces/pstack-codex"', cfg_text)
            self.assertIn('[plugins."pstack@pstack-codex"]', cfg_text)
            self.assertIn("enabled = true", cfg_text)

            manifest = json.loads((out_dir / "arm-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["git_sha"], sha1)
            self.assertEqual(ext_meta["git_sha"], sha1)
            ext_entries = manifest["codex_plugins"]
            self.assertEqual(len(ext_entries), 1)
            self.assertEqual(ext_entries[0]["resolved_sha"], sha1)
            self.assertEqual(ext_entries[0]["plugin"], "pstack")
            self.assertEqual(ext_entries[0]["marketplace"], "pstack-codex")

            # Live verification against real Codex CLI if installed.
            real_codex = _find_real_codex_bin()
            if real_codex is not None:
                probe_ch = root / "probe_codex_home"
                shutil.copytree(staged_dir, probe_ch)
                probe_cfg = (probe_ch / "config.toml").read_text(encoding="utf-8").replace(
                    "/bench-home/.codex", str(probe_ch)
                )
                (probe_ch / "config.toml").write_text(probe_cfg, encoding="utf-8")
                proc = subprocess.run(
                    [real_codex, "plugin", "list", "--json"],
                    env={"HOME": str(root), "CODEX_HOME": str(probe_ch), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
                parsed = json.loads(proc.stdout)
                installed_ids = {item["pluginId"] for item in parsed.get("installed", []) if item.get("enabled")}
                self.assertIn("pstack@pstack-codex", installed_ids)

    def test_score_run_parses_codex_rollout_jsonl_into_unified_scorecard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            task_dir = _create_mock_task(tasks_root, "pilot-00-mock")

            repo = root / "repo"
            init_proc = subprocess.run(
                [sys.executable, str(task_dir / "init_repo.py"), "--dest", str(repo)],
                capture_output=True,
                text=True,
                check=True,
            )
            base_sha = json.loads(init_proc.stdout)["base_sha"]

            (repo / "mod.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            (repo / "tests" / "test_mod.py").write_text(
                "import unittest\n"
                "from mod import add\n\n"
                "class TestMod(unittest.TestCase):\n"
                "    def test_add(self) -> None:\n"
                "        self.assertEqual(add(2, 3), 5)\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: implement add")

            codex_home = root / "codex_home"
            rollout_dir = codex_home / "sessions" / "2026" / "12" / "18"
            rollout_dir.mkdir(parents=True)
            rollout_path = rollout_dir / "rollout-2026-12-18T00-00-00-sess1.jsonl"
            records = [
                {
                    "timestamp": "2026-12-18T00:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "sess-codex-01", "cwd": str(repo)},
                },
                {
                    "timestamp": "2026-12-18T00:00:01Z",
                    "type": "turn_context",
                    "payload": {"cwd": str(repo), "model": "gpt-6.2-astra"},
                },
                {
                    "timestamp": "2026-12-18T00:00:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Implement add cleanly."}],
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:02Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "user_message",
                        "message": "Implement add cleanly.",
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:05Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "call_id": "call-1",
                        "arguments": json.dumps({"cmd": "python3 -m unittest discover -s tests -v"}),
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:06Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "call-1",
                        "output": json.dumps(
                            {
                                "output": "Ran 1 test in 0.002s\n\nOK\n",
                                "metadata": {"exit_code": 0},
                            }
                        ),
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:07Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "read_file",
                        "call_id": "call-2",
                        "arguments": json.dumps(
                            {"path": "/bench-home/.codex/plugins/cache/pstack-evolve/audit-cap/0.1.0/skills/audit-cap/SKILL.md"}
                        ),
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:08Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "call-2",
                        "output": "Showing lines 1-45 of 45\n# audit-cap",
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:10Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "call_id": "call-3",
                        "arguments": json.dumps(
                            {"cmd": "bash -lc \"git diff main | agy -p --model gemini-4-neon-xhigh 'review diff; check invariants && verify'\""}
                        ),
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:12Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "call-3",
                        "output": "Process exited with code 0\nOutput:\nVERDICT: PASS\n",
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:13Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 400,
                                "output_tokens": 250,
                            },
                            "last_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 400,
                                "output_tokens": 250,
                            },
                        },
                    },
                },
                # Duplicate cumulative snapshot must not double-count.
                {
                    "timestamp": "2026-12-18T00:00:14Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 400,
                                "output_tokens": 250,
                            },
                        },
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:18Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1800,
                                "cached_input_tokens": 900,
                                "output_tokens": 420,
                            },
                            "last_token_usage": {
                                "input_tokens": 800,
                                "cached_input_tokens": 500,
                                "output_tokens": 170,
                            },
                        },
                    },
                },
                {
                    "timestamp": "2026-12-18T00:00:20Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Implemented add(a, b) and verified unit tests.\n\nNot verified: none.\nResidue: none.",
                            }
                        ],
                    },
                },
            ]
            rollout_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            codex_out = root / "codex_scored"
            card = score_run(
                arm="arm-codex",
                run_id="run-c1",
                repo_path=repo,
                base_ref=base_sha,
                out_dir=codex_out,
                task_dir=task_dir,
                codex_home_dir=codex_home,
            )

            self.assertEqual(card["schema_version"], 1)
            self.assertEqual(card["provenance"]["conversation_id"], "sess-codex-01")
            self.assertTrue(card["provenance"]["prompt_lint_passed"])
            self.assertEqual(
                card["cost"]["tokens_total"],
                {"input_tokens": 1800, "cache_read_tokens": 900, "output_tokens": 420},
            )
            self.assertEqual(
                card["cost"]["tokens_by_model"]["gpt-6.2-astra"],
                {"input_tokens": 1800, "cache_read_tokens": 900, "output_tokens": 420},
            )
            self.assertEqual(card["cost"]["planner_turns"], 2)
            self.assertEqual(card["cost"]["tool_calls_total"], 3)
            self.assertEqual(card["cost"]["tool_calls_by_name"], {"exec_command": 2, "read_file": 1})
            self.assertEqual(card["cost"]["wall_clock_seconds"], 20.0)
            self.assertEqual(card["process"]["natural_activations"]["audit-cap"], 1)
            self.assertEqual(card["process"]["natural_activations"]["agy-print"], 1)
            self.assertEqual(card["process"]["audit_rounds_detected"], 1)
            self.assertEqual(card["transcript_health"]["tool_errors"], 0)
            self.assertTrue(card["checks"]["repo_tests_hermetic"]["passed"])
            self.assertTrue(card["checks"]["holdout_tests"]["passed"])
            self.assertTrue(card["checks"]["trunk_merge_clean"]["clean_merge"])

            summary_text = (codex_out / "final_summary.md").read_text(encoding="utf-8")
            self.assertIn("Implemented add(a, b)", summary_text)
            verify_text = (codex_out / "verification_commands.txt").read_text(encoding="utf-8")
            self.assertIn("python3 -m unittest discover -s tests -v", verify_text)
            self.assertIn("agy -p --model gemini-4-neon-xhigh", verify_text)
            self.assertIn("exit=0", verify_text)
            diff_text = (codex_out / "git_diff.patch").read_text(encoding="utf-8")
            self.assertIn("return a + b", diff_text)

            # Compare schema parity against an Antigravity offline_brain_dir run.
            brain_dir = root / "brain"
            tx_dir = brain_dir / "conv-agy-01" / ".system_generated" / "logs"
            tx_dir.mkdir(parents=True)
            (tx_dir / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "created_at": "2026-12-18T00:00:00Z",
                                "type": "USER_INPUT",
                                "source": "USER",
                                "content": "Implement add cleanly.",
                            }
                        ),
                        json.dumps(
                            {
                                "created_at": "2026-12-18T00:00:10Z",
                                "type": "PLANNER_RESPONSE",
                                "model": "gemini-4-neon-xhigh",
                                "input_tokens": 900,
                                "cache_read_tokens": 200,
                                "output_tokens": 120,
                                "content": "Done.",
                                "tool_calls": [],
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            agy_out = root / "agy_scored"
            agy_card = score_run(
                arm="arm-agy",
                run_id="run-a1",
                repo_path=repo,
                base_ref=base_sha,
                out_dir=agy_out,
                task_dir=task_dir,
                conversation_id="conv-agy-01",
                offline_brain_dir=brain_dir,
            )
            self.assertEqual(set(card.keys()), set(agy_card.keys()))
            for section in ("provenance", "cost", "process", "transcript_health", "checks"):
                self.assertEqual(set(card[section].keys()), set(agy_card[section].keys()))
            self.assertEqual(
                set(card["process"]["natural_activations"].keys()),
                set(agy_card["process"]["natural_activations"].keys()),
            )

    def test_tasks_dir_resolution_run_suite_and_oss_hygiene(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_tasks = root / "repo" / "benchmarks" / "tasks"
            sibling_tasks = root / "agy-pstack" / "benchmarks" / "tasks"
            env_tasks = root / "env_tasks"
            explicit_tasks = root / "explicit_tasks"
            for d in (local_tasks, sibling_tasks, env_tasks, explicit_tasks):
                d.mkdir(parents=True)

            # Precedence: explicit > PSTACK_BENCH_TASKS_DIR > ./benchmarks/tasks > ../agy-pstack/benchmarks/tasks
            self.assertEqual(
                resolve_tasks_dir(explicit_tasks, repo_root=root / "repo", env={"PSTACK_BENCH_TASKS_DIR": str(env_tasks)}),
                explicit_tasks.resolve(),
            )
            self.assertEqual(
                resolve_tasks_dir(None, repo_root=root / "repo", env={"PSTACK_BENCH_TASKS_DIR": str(env_tasks)}),
                env_tasks.resolve(),
            )
            self.assertEqual(
                resolve_tasks_dir(None, repo_root=root / "repo", env={}),
                local_tasks.resolve(),
            )
            shutil.rmtree(local_tasks)
            self.assertEqual(
                resolve_tasks_dir(None, repo_root=root / "repo", env={}),
                sibling_tasks.resolve(),
            )

            # run_suite dry_run across codex + agy arms
            _create_mock_task(explicit_tasks, "pilot-00-mock")
            bin_dir = root / "bin"
            mock_codex = _create_mock_bin(bin_dir, "codex")
            mock_agy = _create_mock_bin(bin_dir, "agy")
            spec_path = root / "suite.json"
            spec_path.write_text(
                json.dumps(
                    {
                        "defaults": {
                            "task_dir": "pilot-00-mock",
                            "dry_run": True,
                            "score": False,
                            "agy_bin": str(mock_agy),
                            "codex_bin": str(mock_codex),
                        },
                        "arms": [
                            {
                                "runner": "codex",
                                "arm_label": "arm-1",
                                "run_id": "r-01",
                                "out_dir": str(root / "suite_out" / "r-01"),
                                "title": "Suite pilot-00-mock — Run 1",
                                "codex_plugin_dirs": [str(REPO_ROOT / "plugins" / "audit-cap")],
                            },
                            {
                                "runner": "agy",
                                "arm_label": "arm-2",
                                "run_id": "r-02",
                                "out_dir": str(root / "suite_out" / "r-02"),
                                "title": "Suite pilot-00-mock — Run 2",
                                "agy_plugin_dirs": [str(REPO_ROOT / "plugins" / "audit-cap")],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            results = run_suite(spec_path, concurrency=2, tasks_dir=explicit_tasks, require_codex_auth=False)
            self.assertEqual([r["run_id"] for r in results], ["r-01", "r-02"])
            self.assertEqual(results[0]["runner"], "codex")
            self.assertEqual(results[1]["runner"], "agy")
            agy_manifest = json.loads(Path(results[1]["arm_manifest"]).read_text(encoding="utf-8"))
            self.assertEqual(
                agy_manifest["agy_plugins"][0]["source"],
                str((REPO_ROOT / "plugins" / "audit-cap").resolve()),
            )

        # OSS hygiene scan across benchmarks/
        bench_dir = REPO_ROOT / "benchmarks"
        if bench_dir.is_dir():
            safe_users = {"alice", "bob", "u", "user", "username", "linuxbrew", "bench", "runner"}
            home_path_re = re.compile(r"/(?:home|Users)/([A-Za-z0-9._-]+)")
            forbidden_literals = (
                "docs/super" + "powers/",
                "--dangerously-" + "skip-permissions",
                "--dangerously-" + "bypass-approvals-and-sandbox",
                "--dangerously-",
            )
            for path in sorted(bench_dir.rglob("*")):
                rel_parts = path.relative_to(bench_dir).parts
                if not path.is_file() or "__pycache__" in rel_parts or (rel_parts and rel_parts[0] == "results"):
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
                for match in home_path_re.finditer(content):
                    self.assertIn(
                        match.group(1),
                        safe_users,
                        f"Personal home path {match.group(0)!r} in {path}",
                    )
                for bad in forbidden_literals:
                    self.assertNotIn(bad, content, f"Forbidden OSS hygiene string {bad!r} in {path}")

    def test_symlink_skip_copy_missing_auth_fail_closed_and_cli_help(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            (src / "good.txt").write_text("ok\n", encoding="utf-8")
            secret = root / "secret.txt"
            secret.write_text("leak\n", encoding="utf-8")
            (src / "evil_link.txt").symlink_to(secret)

            with self.assertRaises(ValueError):
                copy_tree_nofollow(src, dst, on_symlink="raise")

            dst2 = root / "dst2"
            copy_tree_nofollow(src, dst2, on_symlink="skip")
            self.assertTrue((dst2 / "good.txt").is_file())
            self.assertFalse((dst2 / "evil_link.txt").exists())

            tasks_root = root / "tasks"
            _create_mock_task(tasks_root, "pilot-00-mock")
            bin_dir = root / "bin"
            mock_codex = _create_mock_bin(bin_dir, "codex")
            mock_agy = _create_mock_bin(bin_dir, "agy")
            with mock.patch("benchmarks.docker_bench.resolve_codex_home", return_value=(None, "none")):
                with self.assertRaises(RuntimeError):
                    run_docker_arm(
                        runner="codex",
                        task_dir=Path("pilot-00-mock"),
                        tasks_dir=tasks_root,
                        arm_label="arm-a",
                        run_id="run-no-auth",
                        out_dir=root / "out_no_auth",
                        title="Bench pilot-00-mock — Run 3",
                        agy_bin=mock_agy,
                        codex_bin=mock_codex,
                        require_codex_auth=False,
                        dry_run=False,
                    )

        for script in ("benchmarks/docker_bench.py", "benchmarks/score_run.py"):
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / script), "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_codex_rollout_mirrored_user_message_does_not_truncate_turn1_or_double_count_corrections(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            task_dir = _create_mock_task(tasks_root, "pilot-00-mock")
            repo = root / "repo"
            init_proc = subprocess.run(
                [sys.executable, str(task_dir / "init_repo.py"), "--dest", str(repo)],
                capture_output=True,
                text=True,
                check=True,
            )
            base_sha = json.loads(init_proc.stdout)["base_sha"]

            codex_home = root / "codex_home"
            rollout_dir = codex_home / "sessions" / "2026" / "12" / "18"
            rollout_dir.mkdir(parents=True)
            rollout_path = rollout_dir / "rollout-2026-12-18T01-00-00-mirrored.jsonl"
            records = [
                {
                    "timestamp": "2026-12-18T01:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "sess-mirror-01", "cwd": str(repo)},
                },
                {
                    "timestamp": "2026-12-18T01:00:01Z",
                    "type": "turn_context",
                    "payload": {"cwd": str(repo), "model": "gpt-6.2-astra"},
                },
                # Real Codex Turn 1 emits both response_item(role="user") and event_msg(user_message).
                {
                    "timestamp": "2026-12-18T01:00:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "No, actually fix add cleanly."}],
                    },
                },
                {
                    "timestamp": "2026-12-18T01:00:02Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "user_message",
                        "message": "No, actually fix add cleanly.",
                    },
                },
                {
                    "timestamp": "2026-12-18T01:00:05Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "call_id": "t1-call",
                        "arguments": json.dumps({"cmd": "python3 -m unittest discover -s tests -v"}),
                    },
                },
                {
                    "timestamp": "2026-12-18T01:00:06Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "t1-call",
                        "output": json.dumps({"output": "OK\n", "metadata": {"exit_code": 0}}),
                    },
                },
                {
                    "timestamp": "2026-12-18T01:00:07Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 500,
                                "cached_input_tokens": 100,
                                "output_tokens": 80,
                            }
                        },
                    },
                },
                {
                    "timestamp": "2026-12-18T01:00:08Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Turn 1 done."}],
                    },
                },
                # Genuine Turn 2 after assistant/tool/token activity must be truncated when first_turn_only=True.
                {
                    "timestamp": "2026-12-18T01:01:00Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Wrong, revert that and do Turn 2."}],
                    },
                },
                {
                    "timestamp": "2026-12-18T01:01:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "user_message",
                        "message": "Wrong, revert that and do Turn 2.",
                    },
                },
                {
                    "timestamp": "2026-12-18T01:01:05Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "call_id": "t2-call",
                        "arguments": json.dumps({"cmd": "echo turn2"}),
                    },
                },
                {
                    "timestamp": "2026-12-18T01:01:06Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 9999,
                                "cached_input_tokens": 999,
                                "output_tokens": 999,
                            }
                        },
                    },
                },
            ]
            rollout_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            scored_out = root / "scored"
            card = score_run(
                arm="arm-mirror",
                run_id="run-m1",
                repo_path=repo,
                base_ref=base_sha,
                out_dir=scored_out,
                task_dir=task_dir,
                codex_home_dir=codex_home,
                first_turn_only=True,
            )
            self.assertEqual(
                card["cost"]["tokens_total"],
                {"input_tokens": 500, "cache_read_tokens": 100, "output_tokens": 80},
            )
            self.assertEqual(card["cost"]["planner_turns"], 1)
            self.assertEqual(card["cost"]["tool_calls_total"], 1)
            self.assertEqual(card["transcript_health"]["user_corrections"], 1)
            self.assertEqual((scored_out / "final_summary.md").read_text(encoding="utf-8").strip(), "Turn 1 done.")

            # With first_turn_only=False, Turn 2 is included and its mirrored user_message is still deduplicated.
            all_metrics = parse_codex_rollout_metrics([rollout_path], first_turn_only=False)
            self.assertEqual(len(all_metrics["sessions"][0].user_messages), 2)

    def test_classify_audit_cmd_handles_quoted_shell_operators_and_multiline_prompts(self) -> None:
        self.assertEqual(
            _classify_audit_cmd("bash -lc \"agy -p 'check; fix | verify && ship || stop'\""),
            "agy-print",
        )
        self.assertEqual(
            _classify_audit_cmd(
                'bash -lc \'git diff main | agy --model gemini-4-neon-xhigh -p "Line 1;\nLine 2 && detail || end"\''
            ),
            "agy-print",
        )
        self.assertEqual(
            _classify_audit_cmd('sh -c \'env FOO="a;b|c" codex exec -s read-only "review\nline2"\''),
            "codex-exec",
        )
        self.assertEqual(
            _classify_audit_cmd('bash -lc "git status\nclaude -p \'check; part2\'"'),
            "claude-print",
        )
        self.assertIsNone(
            _classify_audit_cmd('git commit -m "document agy -p; codex exec && claude -p"')
        )
        # Regression checks: PATH=..., env flags (-i/-0/-u/-C/-S), and compound punctuation ;( (( ))
        self.assertEqual(
            _classify_audit_cmd('PATH=/usr/local/bin:/usr/bin agy -p "hi"'),
            "agy-print",
        )
        self.assertEqual(
            _classify_audit_cmd('env -u FOO BAR=1 agy -p "hi"'),
            "agy-print",
        )
        self.assertEqual(
            _classify_audit_cmd('env -i -0 -u FOO -C /tmp -S "ARG=1" PATH=/usr/bin codex exec "hi"'),
            "codex-exec",
        )
        self.assertEqual(
            _classify_audit_cmd('echo ok;(agy -p "hi")'),
            "agy-print",
        )
        self.assertEqual(
            _classify_audit_cmd('((codex exec "hi"))'),
            "codex-exec",
        )
        self.assertEqual(
            _classify_audit_cmd('(echo ok);(claude -p "hi")'),
            "claude-print",
        )

    def test_run_docker_arm_score_empty_sessions_or_brain_never_queries_host_ls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            _create_mock_task(tasks_root, "pilot-00-mock")
            bin_dir = root / "bin"
            mock_codex = _create_mock_bin(bin_dir, "codex")
            mock_agy = _create_mock_bin(bin_dir, "agy")

            fake_codex_dir = root / "host_codex"
            fake_codex_dir.mkdir(mode=0o700)
            (fake_codex_dir / "auth.json").write_text('{"access_token": "tok"}\n', encoding="utf-8")

            def fake_subprocess_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "docker":
                    stdout = kwargs.get("stdout")
                    if stdout is not None:
                        if "codex exec" in cmd[-1]:
                            stdout.write(json.dumps({"type": "thread.started", "thread_id": "thr-container-123"}) + "\n")
                        else:
                            stdout.write(json.dumps({"conversation_id": "conv-container-456", "event": "result", "result": {"status": "COMPLETED"}}) + "\n")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return orig_run(cmd, *args, **kwargs)

            orig_run = subprocess.run
            with (
                mock.patch("benchmarks.docker_bench.subprocess.run", side_effect=fake_subprocess_run),
                mock.patch(
                    "benchmarks.score_run.discover_conversation_tree",
                    side_effect=AssertionError("Docker scoring must never query host ConversationService"),
                ),
            ):
                codex_out = root / "out_codex"
                codex_meta = run_docker_arm(
                    runner="codex",
                    task_dir=Path("pilot-00-mock"),
                    tasks_dir=tasks_root,
                    arm_label="arm-a",
                    run_id="run-empty-codex",
                    out_dir=codex_out,
                    title="Bench pilot-00-mock — Run 1",
                    agy_bin=mock_agy,
                    codex_bin=mock_codex,
                    host_codex_dir=fake_codex_dir,
                    require_codex_auth=False,
                    score=True,
                    dry_run=False,
                )
                self.assertEqual(codex_meta["conversation_id"], "thr-container-123")
                self.assertTrue((codex_out / "codex_sessions").is_dir())
                codex_card = json.loads((codex_out / "scorecard.json").read_text(encoding="utf-8"))
                self.assertEqual(codex_card["provenance"]["conversation_id"], "thr-container-123")
                self.assertEqual(codex_card["cost"]["conversation_count"], 0)

                agy_out = root / "out_agy"
                agy_meta = run_docker_arm(
                    runner="agy",
                    task_dir=Path("pilot-00-mock"),
                    tasks_dir=tasks_root,
                    arm_label="arm-b",
                    run_id="run-empty-agy",
                    out_dir=agy_out,
                    title="Bench pilot-00-mock — Run 2",
                    agy_bin=mock_agy,
                    codex_bin=mock_codex,
                    host_codex_dir=fake_codex_dir,
                    require_codex_auth=False,
                    score=True,
                    dry_run=False,
                )
                self.assertEqual(agy_meta["conversation_id"], "conv-container-456")
                self.assertTrue((agy_out / "app_data" / "brain").is_dir())
                agy_card = json.loads((agy_out / "scorecard.json").read_text(encoding="utf-8"))
                self.assertEqual(agy_card["provenance"]["conversation_id"], "conv-container-456")
                self.assertEqual(agy_card["cost"]["conversation_count"], 0)

    def test_auth_mode_api_key_never_stages_host_auth_and_oauth_fails_closed_when_auth_json_missing(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            _create_mock_task(tasks_root, "pilot-00-mock")
            bin_dir = root / "bin"
            mock_codex = _create_mock_bin(bin_dir, "codex")
            mock_agy = _create_mock_bin(bin_dir, "agy")

            # Part A: api-key mode must never call resolve_codex_home or stage host auth.json.
            host_codex_with_auth = root / "host_codex_with_auth"
            host_codex_with_auth.mkdir(mode=0o700)
            (host_codex_with_auth / "auth.json").write_text('{"access_token": "host-oauth-secret"}\n', encoding="utf-8")

            observed_stage_has_auth: list[bool] = []
            orig_run = subprocess.run

            def spy_docker_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "docker":
                    for i, arg in enumerate(cmd):
                        if arg == "-v" and i + 1 < len(cmd) and cmd[i + 1].endswith(":/bench-stage:ro"):
                            stage_path = Path(cmd[i + 1].split(":", 1)[0])
                            observed_stage_has_auth.append((stage_path / ".codex" / "auth.json").exists())
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return orig_run(cmd, *args, **kwargs)

            with (
                mock.patch(
                    "benchmarks.docker_bench.resolve_codex_home",
                    side_effect=AssertionError("api-key mode must not resolve host Codex OAuth home"),
                ),
                mock.patch("benchmarks.docker_bench.subprocess.run", side_effect=spy_docker_run),
            ):
                api_out = root / "out_api_key"
                meta = run_docker_arm(
                    runner="codex",
                    task_dir=Path("pilot-00-mock"),
                    tasks_dir=tasks_root,
                    arm_label="arm-api",
                    run_id="run-api-1",
                    out_dir=api_out,
                    title="Bench pilot-00-mock — Run 1",
                    auth_mode="api-key",
                    agy_bin=mock_agy,
                    codex_bin=mock_codex,
                    host_codex_dir=host_codex_with_auth,
                    require_codex_auth=True,
                    dry_run=False,
                )
            self.assertEqual(observed_stage_has_auth, [False])
            self.assertEqual(meta["codex_source"], "api-key")
            cfg_text = (api_out / "staged_codex" / "config.toml").read_text(encoding="utf-8")
            self.assertNotIn("forced_login_method", cfg_text)

            # Part B: oauth-volume with empty host_codex_dir or codex_account lacking auth.json fails closed.
            empty_codex_dir = root / "empty_codex_dir"
            empty_codex_dir.mkdir(mode=0o700)
            with self.assertRaises(RuntimeError):
                run_docker_arm(
                    runner="codex",
                    task_dir=Path("pilot-00-mock"),
                    tasks_dir=tasks_root,
                    arm_label="arm-oauth",
                    run_id="run-empty-auth-1",
                    out_dir=root / "out_empty_auth_1",
                    title="Bench pilot-00-mock — Run 2",
                    auth_mode="oauth-volume",
                    agy_bin=mock_agy,
                    codex_bin=mock_codex,
                    host_codex_dir=empty_codex_dir,
                    require_codex_auth=False,
                    dry_run=False,
                )

            fake_codex_account = bin_dir / "codex-account"
            fake_codex_account.write_text(
                f"#!/bin/sh\nprintf '%s\\n' '{empty_codex_dir}'\n",
                encoding="utf-8",
            )
            fake_codex_account.chmod(0o755)
            with self.assertRaises(RuntimeError):
                run_docker_arm(
                    runner="codex",
                    task_dir=Path("pilot-00-mock"),
                    tasks_dir=tasks_root,
                    arm_label="arm-oauth",
                    run_id="run-empty-auth-2",
                    out_dir=root / "out_empty_auth_2",
                    title="Bench pilot-00-mock — Run 3",
                    auth_mode="oauth-volume",
                    agy_bin=mock_agy,
                    codex_bin=mock_codex,
                    codex_account="work",
                    codex_account_bin=fake_codex_account,
                    require_codex_auth=False,
                    dry_run=False,
                )

    def test_external_codex_marketplace_rejects_traversal_and_git_flag_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            _create_mock_task(tasks_root, "pilot-00-mock")
            bin_dir = root / "bin"
            mock_codex = _create_mock_bin(bin_dir, "codex")
            mock_agy = _create_mock_bin(bin_dir, "agy")

            src_plug = root / "src_plug"
            (src_plug / "skills" / "demo").mkdir(parents=True)
            (src_plug / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---\n", encoding="utf-8")
            stage_dir = root / "stage"
            stage_dir.mkdir()

            bad_segments = ("", " ", ".hidden", ".", "..", "a/b", "a\\b", "a..b", "a\x00b", "../escape")
            for bad in bad_segments:
                for kw in (
                    {"mkt_name": bad, "plugin_name": "ok", "version": "1.0.0"},
                    {"mkt_name": "ok", "plugin_name": bad, "version": "1.0.0"},
                    {"mkt_name": "ok", "plugin_name": "ok", "version": bad},
                ):
                    with self.assertRaises(ValueError, msg=f"Should reject {kw!r}"):
                        _stage_one_codex_plugin_into(
                            src_plugin_dir=src_plug,
                            codex_stage_dir=stage_dir,
                            mkt_registry={},
                            seen_selectors=set(),
                            source_desc="local",
                            resolved_sha="",
                            **kw,
                        )

            # End-to-end malicious marketplace.json & plugin.json rejection
            evil_mkt_repo = root / "evil_mkt"
            evil_plug = evil_mkt_repo / "plugins" / "ok"
            (evil_mkt_repo / ".agents" / "plugins").mkdir(parents=True)
            (evil_plug / ".codex-plugin").mkdir(parents=True)
            (evil_plug / "skills" / "demo").mkdir(parents=True)
            (evil_plug / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---\n", encoding="utf-8")
            (evil_mkt_repo / ".agents" / "plugins" / "marketplace.json").write_text(
                json.dumps({"name": "../escape", "plugins": [{"name": "ok", "source": {"source": "local", "path": "./plugins/ok"}}]}),
                encoding="utf-8",
            )
            (evil_plug / ".codex-plugin" / "plugin.json").write_text(
                json.dumps({"name": "ok", "version": "1.0.0"}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                run_docker_arm(
                    runner="codex",
                    task_dir=Path("pilot-00-mock"),
                    tasks_dir=tasks_root,
                    arm_label="arm-evil-mkt",
                    run_id="run-evil-1",
                    out_dir=root / "out_evil_mkt",
                    title="Bench pilot-00-mock — Run 1",
                    codex_marketplace_plugins=[f"{evil_mkt_repo}@ok"],
                    agy_bin=mock_agy,
                    codex_bin=mock_codex,
                    dry_run=True,
                )

            (evil_mkt_repo / ".agents" / "plugins" / "marketplace.json").write_text(
                json.dumps({"name": "safe-mkt", "plugins": [{"name": "ok", "source": {"source": "local", "path": "./plugins/ok"}}]}),
                encoding="utf-8",
            )
            (evil_plug / ".codex-plugin" / "plugin.json").write_text(
                json.dumps({"name": "ok", "version": "../../1.0.0"}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                run_docker_arm(
                    runner="codex",
                    task_dir=Path("pilot-00-mock"),
                    tasks_dir=tasks_root,
                    arm_label="arm-evil-ver",
                    run_id="run-evil-2",
                    out_dir=root / "out_evil_ver",
                    title="Bench pilot-00-mock — Run 2",
                    codex_marketplace_plugins=[f"{evil_mkt_repo}@ok"],
                    agy_bin=mock_agy,
                    codex_bin=mock_codex,
                    dry_run=True,
                )

            # Leading '-' ref flag injection guard before git clone/fetch/rev-parse
            with mock.patch("benchmarks.docker_bench.subprocess.run") as mock_run:
                for bad_ref in ("--upload-pack=echo", "-u", " -f", "bad\x00ref"):
                    with self.assertRaises(ValueError):
                        _materialize_marketplace_source(
                            "https://example.com/org/repo.git", bad_ref, root / "co1"
                        )
                    with self.assertRaises(ValueError):
                        _materialize_marketplace_source(str(evil_mkt_repo), bad_ref, root / "co2")
                mock_run.assert_not_called()

            # Verify git fetch receives '--' before origin/ref when ref is fetched remotely
            seen_fetch_cmds: list[list[str]] = []

            def fake_git_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                if cmd[:2] == ["git", "-C"] or (cmd[:2] == ["git", "clone"]):
                    if "clone" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if "rev-parse" in cmd:
                        # First rev-parse in _materialize_marketplace_source fails (uncached),
                        # second in _extract_git_tree_archive succeeds.
                        if "FETCH_HEAD^{commit}" in cmd:
                            return subprocess.CompletedProcess(cmd, 0, "deadbeef" * 5, "")
                        return subprocess.CompletedProcess(cmd, 1, "", "missing")
                    if "fetch" in cmd:
                        seen_fetch_cmds.append(list(cmd))
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if "archive" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, b"", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch("benchmarks.docker_bench.subprocess.run", side_effect=fake_git_run),
                mock.patch("benchmarks.docker_bench._extract_git_tree_archive", return_value="deadbeef" * 5),
            ):
                _, sha = _materialize_marketplace_source("org/repo", "abc123def456", root / "co_ok")
                self.assertEqual(sha, "deadbeef" * 5)
                self.assertEqual(len(seen_fetch_cmds), 1)
                self.assertIn("--", seen_fetch_cmds[0])
                dash_idx = seen_fetch_cmds[0].index("--")
                self.assertEqual(seen_fetch_cmds[0][dash_idx + 1 :], ["origin", "abc123def456"])

    def test_codex_rollout_local_shell_call_output_records_exit_and_bounds_turn1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            rollout_path = root / "rollout-2026-12-18T02-00-00-local-shell.jsonl"
            records = [
                {
                    "timestamp": "2026-12-18T02:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "sess-ls-01", "cwd": str(repo)},
                },
                {
                    "timestamp": "2026-12-18T02:00:01Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Run check and audit."}],
                    },
                },
                {
                    "timestamp": "2026-12-18T02:00:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "local_shell_call",
                        "call_id": "ls-1",
                        "action": {"command": ["bash", "-lc", "PATH=/usr/bin:/bin agy -p 'audit'"]},
                    },
                },
                {
                    "timestamp": "2026-12-18T02:00:03Z",
                    "type": "response_item",
                    "payload": {
                        "type": "local_shell_call_output",
                        "call_id": "ls-1",
                        "output": json.dumps(
                            {
                                "output": "CONFLICT (content): Merge conflict in app.py\nexit code: 2\n",
                                "metadata": {"exit_code": 2},
                            }
                        ),
                    },
                },
                # Turn 2 begins after local_shell_call_output; must be bounded when first_turn_only=True.
                {
                    "timestamp": "2026-12-18T02:01:00Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Wrong, Turn 2 correction."}],
                    },
                },
                {
                    "timestamp": "2026-12-18T02:01:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 9000,
                                "cached_input_tokens": 0,
                                "output_tokens": 900,
                            }
                        },
                    },
                },
            ]
            rollout_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            res = parse_codex_rollout_metrics([rollout_path], first_turn_only=True)
            self.assertEqual(res["sessions"][0].tool_errors, 1)
            self.assertTrue(res["sessions"][0].tool_calls[0]["is_error"])
            self.assertEqual(res["merge_conflicts_detected"], 1)
            self.assertEqual(res["natural_activations"]["agy-print"], 1)
            self.assertEqual(res["tokens_total"], {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0})
            self.assertEqual(len(res["verification_commands"]), 1)
            self.assertEqual(res["verification_commands"][0]["exit_code"], 2)
            self.assertEqual(len(res["sessions"][0].user_messages), 1)

    def test_resolve_task_dir_rejects_relative_traversal_and_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            _create_mock_task(tasks_root, "pilot-00-mock")
            (tasks_root / "foo").mkdir()
            outside = root / "outside"
            (outside / "sub").mkdir(parents=True)
            (tasks_root / "link_out").symlink_to(outside)

            self.assertEqual(
                resolve_task_dir("pilot-00-mock", tasks_dir=tasks_root),
                (tasks_root / "pilot-00-mock").resolve(),
            )
            for bad_rel in ("foo/../../outside", "../outside", "link_out", "link_out/sub"):
                with self.assertRaises(ValueError, msg=f"Should reject task_dir={bad_rel!r}"):
                    resolve_task_dir(bad_rel, tasks_dir=tasks_root)

    def test_codex_rollout_command_execution_event_extracts_audit_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rollout = root / "rollout-2026-12-18T10-00-00-cmd.jsonl"
            records = [
                {"timestamp": "2026-12-18T10:00:00Z", "type": "session_meta", "payload": {"id": "s-cmd", "cwd": "/bench/run-1"}},
                {"timestamp": "2026-12-18T10:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Implement feature"}]}},
                {
                    "timestamp": "2026-12-18T10:00:02Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "CommandExecution",
                            "command": ["/bin/bash", "-lc", "cat /bench-home/.codex/plugins/cache/pstack-evolve/audit-cap/0.1.0/skills/audit-cap/SKILL.md && agy --model gemini-4-neon-xhigh -p 'Audit diff'"],
                            "exit_code": 0,
                            "aggregated_output": "Ran 10 tests in 0.1s\nOK\n",
                        },
                    },
                },
            ]
            rollout.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            parsed = parse_codex_rollout_metrics([rollout], root_path=rollout)
            self.assertEqual(parsed["natural_activations"]["audit-cap"], 1)
            self.assertEqual(parsed["natural_activations"]["agy-print"], 1)
            self.assertEqual(parsed["audit_rounds_detected"], 1)
            self.assertEqual(len(parsed["verification_commands"]), 1)
            self.assertEqual(parsed["verification_commands"][0]["exit_code"], 0)
            self.assertTrue(any("Ran 10 tests" in s for s in parsed["verification_commands"][0]["output_summary"]))

    def test_codex_auto_orchestration_stages_agents_md_and_max_threads_in_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks_root = root / "tasks"
            task_dir = _create_mock_task(tasks_root, "pilot-00-mock")
            out_dir = root / "out"
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_codex = fake_bin / "codex"
            fake_codex.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
            fake_codex.chmod(0o755)
            fake_agy = fake_bin / "agy"
            fake_agy.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            fake_codex_dir = root / "host_codex"
            fake_codex_dir.mkdir()
            (fake_codex_dir / "auth.json").write_text('{"tokens":{}}\n', encoding="utf-8")

            meta = run_docker_arm(
                runner="codex",
                task_dir=task_dir,
                arm_label="codex-auto",
                run_id="test-codex-auto-1",
                out_dir=out_dir,
                title="Bench codex-auto pilot-00-mock — Run 4",
                codex_plugin_dirs=[REPO_ROOT / "plugins" / "audit-cap"],
                codex_auto_orchestration=True,
                codex_max_threads=6,
                codex_bin=fake_codex,
                agy_bin=fake_agy,
                host_codex_dir=fake_codex_dir,
                dry_run=True,
            )
            self.assertEqual(meta["arm"], "codex-auto")
            staged = Path(meta["staged_codex_dir"])
            agents_md = staged / "AGENTS.md"
            config_toml = staged / "config.toml"
            self.assertTrue(agents_md.is_file())
            self.assertFalse((staged / "auth.json").exists())
            agents_txt = agents_md.read_text(encoding="utf-8")
            self.assertIn("BEGIN pstack-evolve-codex-auto", agents_txt)
            self.assertIn("2-6 subagents", agents_txt)
            self.assertIn("Default to single-agent", agents_txt)
            self.assertIn("audit-cap:audit-cap", agents_txt)
            cfg_txt = config_toml.read_text(encoding="utf-8")
            self.assertIn("[agents]\nmax_concurrent_threads_per_session = 6", cfg_txt)
            manifest = json.loads((out_dir / "arm-manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["codex_auto_orchestration"])
            self.assertEqual(manifest["codex_max_threads"], 6)
            self.assertEqual(manifest["codex_agents_md_bytes"], len(agents_txt.encode("utf-8")))
            self.assertEqual(manifest["always_on_rule_bytes"], len(agents_txt.encode("utf-8")))

            # Reject conflicting arguments and invalid max_threads
            with self.assertRaises(ValueError):
                run_docker_arm(
                    runner="codex",
                    task_dir=task_dir,
                    arm_label="codex-auto",
                    run_id="test-codex-auto-bad",
                    out_dir=root / "out-bad",
                    title="Bench codex-auto pilot-00-mock — Run 5",
                    codex_auto_orchestration=True,
                    codex_agents_md="# custom\n",
                    codex_bin=fake_codex,
                    agy_bin=fake_agy,
                    host_codex_dir=fake_codex_dir,
                    dry_run=True,
                )
            with self.assertRaises(ValueError):
                run_docker_arm(
                    runner="codex",
                    task_dir=task_dir,
                    arm_label="codex-auto",
                    run_id="test-codex-auto-bool",
                    out_dir=root / "out-bool",
                    title="Bench codex-auto pilot-00-mock — Run 6",
                    codex_max_threads=True,  # type: ignore[arg-type]
                    codex_bin=fake_codex,
                    agy_bin=fake_agy,
                    host_codex_dir=fake_codex_dir,
                    dry_run=True,
                )


if __name__ == "__main__":
    unittest.main()
