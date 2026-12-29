"""Tests for HarnessAdapter protocol, registry, Antigravity adapter, Codex adapter, and Claude stub."""

from __future__ import annotations

import http.server
import json
import os
import shlex
import stat
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from core.pstack_evolve.adapters import (
    HarnessAdapter,
    NormalizedSession,
    PointerResult,
    ScanBatch,
    ScheduleResult,
    get_adapters,
    resolve_codex_home,
)
from core.pstack_evolve.adapters.antigravity import AntigravityAdapter
from core.pstack_evolve.adapters.claude import ClaudeAdapter
from core.pstack_evolve.adapters.codex import CodexAdapter
from core.pstack_evolve.pointer import MARKER_BEGIN, MARKER_END, POINTER_MAX_BYTES


def _write_fake_codex_account_cli(path: Path, mapping: dict[str, Path | str], active: str) -> None:
    str_mapping = {k: str(v) for k, v in mapping.items()}
    py_code = "\n".join(
        [
            "import sys",
            f"MAPPING = {str_mapping!r}",
            f"ACTIVE = {active!r}",
            "args = sys.argv[1:]",
            "if not args or args[0] != 'path':",
            "    sys.exit(2)",
            "name = args[1] if len(args) > 1 else ACTIVE",
            "if name not in MAPPING:",
            "    sys.stderr.write(f'unknown profile: {name}\\n')",
            "    sys.exit(1)",
            "print(MAPPING[name])",
        ]
    )
    script = f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(py_code)} \"$@\"\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


class TestAdapters(unittest.TestCase):
    def test_codex_adapter_scans_date_bucketed_rollouts_filters_cwd_excludes_self_dream_and_tolerates_corrupt_lines(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_root = root / "Projects"
            alpha_dir = projects_root / "alpha"
            alpha_dir.mkdir(parents=True)
            memory_dir = projects_root / ".pstack-evolve" / "memory"
            memory_dir.mkdir(parents=True)

            codex_home = root / "codex_home"
            bucket = codex_home / "sessions" / "2026" / "12" / "17"
            bucket.mkdir(parents=True)
            # Corrupt/unreadable SQLite file must never be opened or queried.
            bad_db = codex_home / "state_5.sqlite"
            bad_db.write_bytes(b"NOT_SQLITE")
            bad_db.chmod(0o000)

            good_rollout = bucket / "rollout-good.jsonl"
            good_lines = [
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:00Z",
                        "type": "session_meta",
                        "payload": {
                            "id": "sess-good-01",
                            "timestamp": "2026-12-17T10:00:00Z",
                            "cwd": str(alpha_dir),
                            "originator": "codex_cli_rs",
                            "source": "cli",
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:05Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "<environment_context>\n<cwd>/tmp</cwd>\n</environment_context>"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:10Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": "No, instead stop leaking sk-proj-SecretToken1234567890abcdef in tests!",
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:20Z",
                        "type": "response_item",
                        "payload": {
                            "type": "function_call",
                            "name": "exec",
                            "call_id": "call-1",
                            "arguments": json.dumps({"cmd": "pytest tests/test_x.py"}),
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:21Z",
                        "type": "response_item",
                        "payload": {
                            "type": "function_call_output",
                            "call_id": "call-1",
                            "output": "Script failed\nWall time 0.2 seconds\nOutput:\nAssertionError",
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:30Z",
                        "type": "response_item",
                        "payload": {
                            "type": "function_call",
                            "name": "exec",
                            "call_id": "call-2",
                            "arguments": json.dumps({"cmd": "agy --model gemini-4-neon-xhigh -p 'review diff'"}),
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:32Z",
                        "type": "response_item",
                        "payload": {
                            "type": "custom_tool_call",
                            "name": "apply_patch",
                            "call_id": "call-3",
                            "input": "*** Begin Patch\n*** Update File: README.md\n+codex exec -s read-only\n+agy -p audit\n+claude -p check\n*** End Patch\n",
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:35Z",
                        "type": "event_msg",
                        "payload": {"type": "turn_aborted", "reason": "interrupted"},
                    }
                ),
                '{"timestamp": "2026-12-17T10:00:40Z", "type": "response_item", "payload": {"truncated": ',
            ]
            good_rollout.write_text("\n".join(good_lines) + "\n", encoding="utf-8")

            outside_rollout = bucket / "rollout-outside.jsonl"
            outside_rollout.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "sess-outside", "cwd": "/tmp/other"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            dotdir_rollout = bucket / "rollout-dotdir.jsonl"
            dotdir_rollout.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "sess-dotdir", "cwd": str(projects_root / ".worktrees" / "wt1")},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            self_dream_cwd = bucket / "rollout-self-dream.jsonl"
            self_dream_cwd.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "sess-dream-cwd", "cwd": str(memory_dir)},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            self_dream_env = bucket / "rollout-self-dream-env.jsonl"
            self_dream_env.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "timestamp": "2026-12-17T10:00:00Z",
                                "type": "session_meta",
                                "payload": {
                                    "id": "sess-dream-env",
                                    "cwd": str(alpha_dir),
                                    "env": {"PSTACK_EVOLVE_DREAM_RUN": "1"},
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": "2026-12-17T10:00:05Z",
                                "type": "response_item",
                                "payload": {
                                    "type": "message",
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": "No, wrong draft!"}],
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            sym_rollout = bucket / "rollout-symlink.jsonl"
            sym_rollout.symlink_to(good_rollout)

            adapter = CodexAdapter()
            self.assertIsInstance(adapter, HarnessAdapter)

            with mock.patch("sqlite3.connect", side_effect=AssertionError("SQLite must never be touched")):
                batch = adapter.scan_sessions(
                    projects_root,
                    memory_dir,
                    datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc),
                    env={"CODEX_HOME": str(codex_home)},
                    home=root,
                )

            try:
                self.assertIsInstance(batch, ScanBatch)
                self.assertEqual(batch.harness, "codex")
                self.assertEqual(len(batch.sessions), 1)
                sess = batch.sessions[0]
                self.assertIsInstance(sess, NormalizedSession)
                self.assertEqual(sess.session_id, "sess-good-01")
                self.assertEqual(sess.project_slug, "alpha")
                self.assertEqual(sess.cwd, str(alpha_dir))
                self.assertEqual(sess.aborted_turns, 1)
                self.assertEqual(sess.tool_errors, 1)
                self.assertEqual(sess.audit_invocations, 1)
                self.assertEqual(len(sess.tool_calls), 3)
                patch_calls = [tc for tc in sess.tool_calls if tc["name"] == "apply_patch"]
                self.assertEqual(len(patch_calls), 1)
                self.assertFalse(patch_calls[0]["is_audit"])
                self.assertEqual(patch_calls[0]["command"], "")
                self.assertEqual(len(sess.user_messages), 1)
                self.assertNotIn("sk-proj-", sess.user_messages[0])
                self.assertIn("[REDACTED]", sess.user_messages[0])

                # Small tail_bytes still preserves initial session_meta.payload.cwd
                filler = json.dumps(
                    {
                        "timestamp": "2026-12-17T10:00:08Z",
                        "type": "response_item",
                        "payload": {"type": "reasoning", "summary": "x" * 250},
                    }
                )
                big_rollout = bucket / "rollout-big.jsonl"
                big_rollout.write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "timestamp": "2026-12-17T10:00:00Z",
                                    "type": "session_meta",
                                    "payload": {"id": "sess-big", "cwd": str(alpha_dir)},
                                }
                            ),
                            *([filler] * 8),
                            json.dumps(
                                {
                                    "timestamp": "2026-12-17T10:01:00Z",
                                    "type": "event_msg",
                                    "payload": {"type": "turn_aborted", "reason": "interrupted"},
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                tail_batch = adapter.scan_sessions(
                    projects_root,
                    memory_dir,
                    datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc),
                    env={"CODEX_HOME": str(codex_home)},
                    home=root,
                    tail_bytes=600,
                )
                big_sessions = [s for s in tail_batch.sessions if s.session_id == "sess-big"]
                self.assertEqual(len(big_sessions), 1)
                self.assertTrue(big_sessions[0].truncated)
                self.assertEqual(big_sessions[0].aborted_turns, 1)
            finally:
                bad_db.chmod(0o600)

    def test_codex_adapter_install_pointer_and_systemd_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_home = root / "codex_home"
            codex_home.mkdir()
            agents_md = codex_home / "AGENTS.md"
            agents_md.write_text("# User Codex Rules\n\nKeep diffs small.\n", encoding="utf-8")
            agents_md.chmod(0o640)

            memory_dir = root / "Projects" / ".pstack-evolve" / "memory"
            memory_dir.mkdir(parents=True)
            systemd_dir = root / "config" / "systemd" / "user"

            adapter = CodexAdapter()
            ptr = adapter.install_pointer(memory_dir, env={"CODEX_HOME": str(codex_home)}, home=root)
            self.assertIsInstance(ptr, PointerResult)
            self.assertEqual(ptr.harness, "codex")
            self.assertEqual(ptr.path, agents_md.resolve())
            self.assertLessEqual(ptr.bytes, POINTER_MAX_BYTES)
            self.assertTrue(ptr.changed)

            updated = agents_md.read_text(encoding="utf-8")
            self.assertIn("# User Codex Rules", updated)
            self.assertIn("Keep diffs small.", updated)
            self.assertEqual(updated.count(MARKER_BEGIN), 1)
            self.assertEqual(updated.count(MARKER_END), 1)
            self.assertEqual(stat.S_IMODE(agents_md.stat().st_mode), 0o640)

            with mock.patch("subprocess.run", side_effect=AssertionError("Must not execute systemctl")):
                sched = adapter.install_schedule(
                    memory_dir,
                    projects_root=root / "Projects",
                    systemd_dir=systemd_dir,
                    env={"CODEX_HOME": str(codex_home)},
                    home=root,
                )

            self.assertIsInstance(sched, ScheduleResult)
            self.assertEqual(sched.harness, "codex")
            self.assertEqual(sched.activation_hint, "systemctl --user enable --now pstack-evolve-dream.timer")
            service_path = systemd_dir / "pstack-evolve-dream.service"
            timer_path = systemd_dir / "pstack-evolve-dream.timer"
            self.assertEqual(sched.written_paths, [service_path.resolve(), timer_path.resolve()])
            self.assertTrue(service_path.is_file())
            self.assertTrue(timer_path.is_file())

            svc_text = service_path.read_text(encoding="utf-8")
            self.assertIn("Environment=PSTACK_EVOLVE_DREAM_RUN=1", svc_text)
            self.assertIn(f"codex exec -C {memory_dir.resolve()} -s workspace-write", svc_text)
            self.assertNotIn("--dangerously-", svc_text)

            timer_text = timer_path.read_text(encoding="utf-8")
            self.assertIn("OnCalendar=*-*-* 23:00:00", timer_text)

            cron_sched = adapter.install_schedule(
                memory_dir,
                projects_root=root / "Projects",
                schedule_format="cron",
                env={"CODEX_HOME": str(codex_home)},
                home=root,
            )
            self.assertEqual(cron_sched.written_paths, [])
            self.assertIn("PSTACK_EVOLVE_DREAM_RUN=1", cron_sched.activation_hint)
            self.assertIn(f"codex exec -C {memory_dir.resolve()} -s workspace-write", cron_sched.activation_hint)

            # Spaces, '$', and bare non-default codex_bin in systemd Environment= and ExecStart=
            spaced_codex = root / "codex home $dir"
            spaced_codex.mkdir()
            spaced_mem = root / "Projects" / "mem $1" / "memory"
            spaced_mem.mkdir(parents=True)
            spaced_systemd = root / "config" / "systemd_spaced" / "user"
            with mock.patch("subprocess.run", side_effect=AssertionError("Must not execute systemctl")):
                spaced_sched = adapter.install_schedule(
                    spaced_mem,
                    projects_root=root / "Projects",
                    systemd_dir=spaced_systemd,
                    codex_bin="my-codex",
                    env={"CODEX_HOME": str(spaced_codex)},
                    home=root,
                )
            spaced_svc = (spaced_systemd / "pstack-evolve-dream.service").read_text(encoding="utf-8")
            self.assertEqual(len(spaced_sched.written_paths), 2)
            self.assertIn(f'Environment="CODEX_HOME={spaced_codex.resolve()}'.replace("$", "$$") + '"', spaced_svc)
            self.assertNotIn("Environment=CODEX_HOME=\"", spaced_svc)
            self.assertIn('ExecStart=/usr/bin/env my-codex exec -C "', spaced_svc)
            self.assertIn("mem $$1/memory", spaced_svc)

    def test_antigravity_adapter_offline_graceful_partial_discovery_and_loopback_ls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            projects_root = home / "Projects"
            repo_dir = projects_root / "alpha"
            repo_dir.mkdir(parents=True)
            memory_dir = projects_root / ".pstack-evolve" / "memory"
            memory_dir.mkdir(parents=True)

            agy_cfg_dir = home / ".gemini" / "config"
            projects_cfg = agy_cfg_dir / "projects"
            projects_cfg.mkdir(parents=True)
            app_data = home / ".gemini" / "antigravity"
            brain_cid_dir = app_data / "brain" / "conv-offline-should-never-be-globbed" / ".system_generated" / "logs"
            brain_cid_dir.mkdir(parents=True)
            (brain_cid_dir / "transcript.jsonl").write_text(
                json.dumps({"type": "USER_INPUT", "content": "No, wrong!"}) + "\n",
                encoding="utf-8",
            )

            adapter = AntigravityAdapter()
            self.assertIsInstance(adapter, HarnessAdapter)
            self.assertTrue(adapter.detect(env={}, home=home))

            # Offline (missing ANTIGRAVITY_LS_ADDRESS) returns partial_discovery=True and never globs brain/*/
            offline_batch = adapter.scan_sessions(projects_root, memory_dir, None, env={}, home=home)
            self.assertTrue(offline_batch.partial_discovery)
            self.assertEqual(offline_batch.sessions, [])
            self.assertTrue(offline_batch.warnings)

            # Non-loopback ANTIGRAVITY_LS_ADDRESS must fail closed with ValueError
            with self.assertRaises(ValueError):
                adapter.scan_sessions(
                    projects_root,
                    memory_dir,
                    None,
                    env={"ANTIGRAVITY_LS_ADDRESS": "example.com:8080", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                    home=home,
                )

            # install_schedule writes sidecar.json without touching config.json
            config_path = agy_cfg_dir / "config.json"
            original_cfg = json.dumps({"sidecars": {"pstack-evolve-dream": {"enabled": False}}}, indent=2) + "\n"
            config_path.write_text(original_cfg, encoding="utf-8")

            ptr = adapter.install_pointer(memory_dir, env={}, home=home)
            self.assertEqual(ptr.harness, "antigravity")
            self.assertLessEqual(ptr.bytes, POINTER_MAX_BYTES)
            self.assertTrue(ptr.changed)
            self.assertEqual(stat.S_IMODE(ptr.path.stat().st_mode), 0o600)

            sched = adapter.install_schedule(
                memory_dir,
                projects_root=projects_root,
                tz="UTC",
                env={},
                home=home,
            )
            self.assertEqual(sched.harness, "antigravity")
            self.assertEqual(len(sched.written_paths), 1)
            sidecar_path = sched.written_paths[0]
            self.assertTrue(sidecar_path.is_file())
            sc_data = json.loads(sidecar_path.read_text(encoding="utf-8"))
            self.assertEqual(sc_data["builtin"], "schedule")
            self.assertIn("CRON_TZ=UTC 0 23 * * *", sc_data["args"][0])
            self.assertEqual(config_path.read_text(encoding="utf-8"), original_cfg)
            self.assertTrue(any("config.json" in w for w in sched.warnings))

            # Loopback ListConversations server + transcript.jsonl scan
            (projects_cfg / "proj-alpha.json").write_text(
                json.dumps(
                    {
                        "id": "proj-alpha",
                        "name": "alpha",
                        "projectResources": {"resources": [{"folderUri": repo_dir.as_uri()}]},
                    }
                ),
                encoding="utf-8",
            )
            cid = "conv-live-01"
            live_t = app_data / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            live_t.parent.mkdir(parents=True)
            live_t.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "USER_INPUT",
                                "content": "No, actually drop sk-proj-SecretValue998877665544 from fixtures",
                            }
                        ),
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "tool_calls": [
                                    {"name": "run_command", "arguments": {"CommandLine": "codex exec -s read-only"}}
                                ],
                            }
                        ),
                        json.dumps(
                            {
                                "type": "GENERIC",
                                "status": "DONE",
                                "content": "Command exited with code 1",
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            class _LsHandler(http.server.BaseHTTPRequestHandler):
                def do_POST(self) -> None:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    payload = {
                        "conversations": [
                            {
                                "id": cid,
                                "annotations": {"title": "Refactor adapter"},
                                "state": {"updateTime": "2026-12-17T12:00:00Z", "runState": "DONE"},
                                "metadata": {"createTime": "2026-12-17T11:55:00Z"},
                            }
                        ]
                    }
                    self.wfile.write(json.dumps(payload).encode("utf-8"))

                def log_message(self, fmt: str, *args) -> None:
                    pass

            server = http.server.HTTPServer(("127.0.0.1", 0), _LsHandler)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                live_batch = adapter.scan_sessions(
                    projects_root,
                    memory_dir,
                    datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc),
                    env={
                        "ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{port}",
                        "ANTIGRAVITY_CSRF_TOKEN": "fake-csrf",
                    },
                    home=home,
                )
            finally:
                server.shutdown()
                server.server_close()

            self.assertFalse(live_batch.partial_discovery)
            self.assertEqual(len(live_batch.sessions), 1)
            lsess = live_batch.sessions[0]
            self.assertEqual(lsess.session_id, cid)
            self.assertEqual(lsess.project_slug, "alpha")
            self.assertEqual(lsess.audit_invocations, 1)
            self.assertEqual(lsess.tool_errors, 1)
            self.assertNotIn("sk-proj-", lsess.user_messages[0])
            self.assertIn("[REDACTED]", lsess.user_messages[0])

            # 3xx redirect must fail closed without reflecting response body
            class _RedirectHandler(http.server.BaseHTTPRequestHandler):
                def do_POST(self) -> None:
                    self.send_response(302)
                    self.send_header("Location", "http://evil.invalid/steal")
                    self.end_headers()
                    self.wfile.write(b"SENSITIVE_BODY_LEAK")

                def log_message(self, fmt: str, *args) -> None:
                    pass

            redir_srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
            redir_port = redir_srv.server_address[1]
            rt = threading.Thread(target=redir_srv.serve_forever, daemon=True)
            rt.start()
            try:
                redir_batch = adapter.scan_sessions(
                    projects_root,
                    memory_dir,
                    None,
                    env={
                        "ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{redir_port}",
                        "ANTIGRAVITY_CSRF_TOKEN": "fake-csrf",
                    },
                    home=home,
                )
            finally:
                redir_srv.shutdown()
                redir_srv.server_close()

            self.assertTrue(redir_batch.partial_discovery)
            self.assertTrue(redir_batch.warnings)
            self.assertFalse(any("SENSITIVE_BODY_LEAK" in w for w in redir_batch.warnings))

    def test_codex_home_resolution_precedence_and_flag_injection_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()

            dot_codex = home / ".codex"
            dot_codex.mkdir()
            acct_active = root / "acct_active"
            acct_active.mkdir()
            acct_named = root / "acct_named"
            acct_named.mkdir()
            env_codex = root / "env_codex"
            env_codex.mkdir()
            explicit_codex = root / "explicit_codex"
            explicit_codex.mkdir()

            cli_path = root / "bin" / "codex-account"
            cli_path.parent.mkdir()
            _write_fake_codex_account_cli(
                cli_path,
                {"work": acct_named, "active": acct_active, "empty": "   "},
                active="active",
            )

            # 1. --codex-dir wins over everything
            p, src = resolve_codex_home(
                explicit_dir=explicit_codex,
                codex_account="work",
                env={"CODEX_HOME": str(env_codex), "PATH": str(cli_path.parent)},
                home=home,
            )
            self.assertEqual(p, explicit_codex.resolve())
            self.assertEqual(src, f"explicit:{explicit_codex.name}")

            # 2. --codex-account wins over $CODEX_HOME, active profile, and ~/.codex
            p, src = resolve_codex_home(
                codex_account="work",
                env={"CODEX_HOME": str(env_codex), "PATH": str(cli_path.parent)},
                home=home,
            )
            self.assertEqual(p, acct_named.resolve())
            self.assertEqual(src, "codex-account:work")

            # 3. $CODEX_HOME wins over codex-account path and ~/.codex
            p, src = resolve_codex_home(
                env={"CODEX_HOME": str(env_codex), "PATH": str(cli_path.parent)},
                home=home,
            )
            self.assertEqual(p, env_codex.resolve())
            self.assertEqual(src, "env:CODEX_HOME")

            # 4. codex-account path (active) wins over ~/.codex
            p, src = resolve_codex_home(
                env={"PATH": str(cli_path.parent)},
                home=home,
            )
            self.assertEqual(p, acct_active.resolve())
            self.assertEqual(src, f"codex-account:{acct_active.name}")

            # 5. ~/.codex fallback when codex-account CLI is absent
            p, src = resolve_codex_home(env={}, home=home)
            self.assertEqual(p, dot_codex.resolve())
            self.assertEqual(src, "default-dot-codex")

            # 6. Flag injection guard rejects --help and empty stdout never resolves to CWD
            with self.assertRaises(ValueError):
                resolve_codex_home(codex_account="--help", env={}, home=home, codex_account_bin=cli_path)
            with self.assertRaises(ValueError):
                resolve_codex_home(codex_account="empty", env={}, home=home, codex_account_bin=cli_path)

            # 7. Registry & Claude stub sanity check
            (home / ".claude").mkdir()
            (home / ".gemini" / "config").mkdir(parents=True)
            auto_adapters = get_adapters("auto", env={}, home=home)
            self.assertEqual([a.name for a in auto_adapters], ["antigravity", "codex", "claude"])
            with self.assertRaises(ValueError):
                get_adapters("unknown-cli", env={}, home=home)
            claude_batch = ClaudeAdapter().scan_sessions(root / "Projects", root / "mem", None, home=home)
            self.assertTrue(claude_batch.partial_discovery)
            self.assertTrue(any("Phase 2" in w for w in claude_batch.warnings))

    def test_codex_auto_orchestration_upserts_agents_md_and_config_toml_safely(self) -> None:
        from core.pstack_evolve.adapters.codex import _extract_user_texts, upsert_codex_agents_max_threads

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_home = root / "codex_home"
            codex_home.mkdir()
            cfg = codex_home / "config.toml"
            cfg.write_text(
                'model = "gpt-6.2-astra"\n\n# Existing comment\n[plugins."audit-cap@pstack-evolve"]\nenabled = true\n',
                encoding="utf-8",
            )
            cfg.chmod(0o640)

            res1 = CodexAdapter().install_auto_orchestration(
                max_threads=6,
                codex_home=codex_home,
                env={},
                home=root,
            )
            self.assertTrue(res1["agents_changed"])
            self.assertTrue(res1["config_changed"])
            self.assertEqual(res1["max_threads"], 6)
            self.assertLessEqual(res1["agents_bytes"], 700)
            self.assertEqual(os.stat(cfg).st_mode & 0o777, 0o640)
            cfg_txt = cfg.read_text(encoding="utf-8")
            self.assertIn("# Existing comment", cfg_txt)
            self.assertIn('[plugins."audit-cap@pstack-evolve"]', cfg_txt)
            self.assertIn("[agents]\nmax_concurrent_threads_per_session = 6\n", cfg_txt)

            # Idempotent re-run & update in place
            res2 = CodexAdapter().install_auto_orchestration(
                max_threads=6,
                codex_home=codex_home,
                env={},
                home=root,
            )
            self.assertFalse(res2["agents_changed"])
            self.assertFalse(res2["config_changed"])

            res3 = upsert_codex_agents_max_threads(cfg, max_threads=8)
            self.assertTrue(res3["changed"])
            updated_cfg = cfg.read_text(encoding="utf-8")
            self.assertIn("max_concurrent_threads_per_session = 8", updated_cfg)
            self.assertEqual(updated_cfg.count("[agents]"), 1)

            # Symlink refusal
            link_cfg = root / "link.toml"
            link_cfg.symlink_to(cfg)
            with self.assertRaises(ValueError):
                upsert_codex_agents_max_threads(link_cfg, max_threads=6)

            # Global AGENTS.md boilerplate injected by Codex 0.179+ is filtered out of user messages
            filtered = _extract_user_texts(
                [
                    {"type": "input_text", "text": "# AGENTS.md instructions\n\n<INSTRUCTIONS>\n..."},
                    {"type": "input_text", "text": "Fix the bug in app.py"},
                ]
            )
            self.assertEqual(filtered, ["Fix the bug in app.py"])


if __name__ == "__main__":
    unittest.main()
