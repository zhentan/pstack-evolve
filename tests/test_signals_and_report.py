"""Tests for cross-harness friction signals, (date, harness) telemetry dedup, decisions, eval cases, and weekly reports."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from core.pstack_evolve.adapters import NormalizedSession, ScanBatch
from core.pstack_evolve.pointer import (
    MARKER_BEGIN,
    MARKER_END,
    POINTER_MAX_BYTES,
    upsert_marked_pointer,
    write_standalone_pointer,
)
from core.pstack_evolve.report import add_eval_case, generate_weekly_report, record_decision
from core.pstack_evolve.signals import append_routine_run_log, run_dream_scan


class TestSignalsAndReport(unittest.TestCase):
    def test_dream_scan_merges_antigravity_and_codex_and_deduplicates_daily_telemetry_by_date_harness(
        self,
    ) -> None:
        # Review Focus #3: running /dream twice on same UTC date deduplicates daily_telemetry.jsonl by (date, harness).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_root = root / "Projects"
            projects_root.mkdir()
            memory_dir = projects_root / ".pstack-evolve" / "memory"
            (memory_dir / "metrics").mkdir(parents=True)
            (memory_dir / "inbox.md").write_text(
                "# Daytime Inbox\n"
                "<!-- ignore template comment -->\n"
                "- Remember to scrub sk-proj-InboxSecret1234567890abcdef from fixtures\n"
                "- Default pytest runs to offline mode\n",
                encoding="utf-8",
            )

            # Seed an earlier UTC date row that must remain intact across later upserts.
            telemetry_path = memory_dir / "metrics" / "daily_telemetry.jsonl"
            prior_row = {
                "date": "2026-12-17",
                "harness": "codex",
                "ts": "2026-12-17T23:00:00Z",
                "window_hours": 24,
                "projects_scanned": 1,
                "conversations_scanned": 2,
                "corrections": 1,
                "retry_loops": 0,
                "tool_errors": 0,
                "permission_denials": 0,
                "stalls": 0,
                "audit_spikes": 0,
                "inbox_items": 0,
            }
            telemetry_path.write_text(json.dumps(prior_row, sort_keys=True) + "\n", encoding="utf-8")

            agy_session_1 = NormalizedSession(
                harness="antigravity",
                session_id="agy-conv-1",
                project_slug="alpha",
                cwd=str(projects_root / "alpha"),
                started_at="2026-12-18T09:00:00Z",
                user_messages=[
                    "No, instead stop leaking sk-proj-AgySecret1234567890abcdef in logs!"
                ],
                tool_calls=[
                    {
                        "name": "run_command",
                        "command": "pytest tests/test_a.py",
                        "digest": "1111222233334444",
                        "status": "ERROR",
                        "is_error": True,
                    },
                    {
                        "name": "run_command",
                        "command": "pytest tests/test_a.py",
                        "digest": "1111222233334444",
                        "status": "ERROR",
                        "is_error": True,
                    },
                    {
                        "name": "run_command",
                        "command": "cat /etc/shadow",
                        "digest": "5555666677778888",
                        "status": "DENIED",
                        "is_denial": True,
                    },
                ],
                aborted_turns=1,
                audit_invocations=4,
                tool_errors=2,
                permission_denials=1,
            )
            codex_session_1 = NormalizedSession(
                harness="codex",
                session_id="codex-sess-1",
                project_slug="beta",
                cwd=str(projects_root / "beta"),
                started_at="2026-12-18T09:30:00Z",
                user_messages=[
                    "Actually revert that change and don't touch ghp_1234567890abcdefghijklmnopqrstuvwxyz."
                ],
                tool_calls=[
                    {"name": "exec", "command": "cargo test --offline", "status": "ERROR"},
                    {"name": "exec", "command": "cargo test --offline", "status": "ERROR"},
                ],
                aborted_turns=0,
                audit_invocations=1,
                tool_errors=2,
            )
            batch_agy_1 = ScanBatch(
                harness="antigravity",
                sessions=[agy_session_1],
                partial_discovery=False,
                warnings=[],
                projects_scanned=1,
            )
            batch_codex_1 = ScanBatch(
                harness="codex",
                sessions=[codex_session_1],
                partial_discovery=False,
                warnings=[],
                projects_scanned=1,
            )

            t1 = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
            res1 = run_dream_scan(
                memory_dir=memory_dir,
                projects_root=projects_root,
                batches=[batch_agy_1, batch_codex_1],
                now_utc=t1,
            )
            self.assertEqual(res1["date"], "2026-12-18")
            self.assertEqual(res1["totals"]["conversations"], 2)
            self.assertEqual(res1["totals"]["corrections"], 2)
            self.assertEqual(res1["totals"]["retry_loops"], 2)
            self.assertEqual(res1["totals"]["tool_errors"], 4)
            self.assertEqual(res1["totals"]["permission_denials"], 1)
            self.assertEqual(res1["totals"]["stalls"], 1)
            self.assertEqual(res1["totals"]["audit_spikes"], 1)
            self.assertEqual(len(res1["inbox_items"]), 2)
            for item in res1["inbox_items"]:
                self.assertNotIn("sk-proj-", item)
            self.assertTrue(any("[REDACTED]" in item for item in res1["inbox_items"]))

            all_snippets = [sn["text"] for s in res1["sessions"] for sn in s["snippets"]]
            self.assertEqual(len(all_snippets), 2)
            for snip in all_snippets:
                self.assertNotIn("sk-proj-", snip)
                self.assertNotIn("ghp_1234", snip)
                self.assertIn("[REDACTED]", snip)

            # Telemetry must contain zero snippet prose or inbox prose and 0600 permissions.
            self.assertEqual(stat.S_IMODE(telemetry_path.stat().st_mode), 0o600)
            tel_raw_1 = telemetry_path.read_text(encoding="utf-8")
            self.assertNotIn("InboxSecret", tel_raw_1)
            self.assertNotIn("offline mode", tel_raw_1)
            self.assertNotIn("AgySecret", tel_raw_1)
            rows_1 = [json.loads(ln) for ln in tel_raw_1.splitlines() if ln.strip()]
            self.assertEqual(len(rows_1), 3)  # 2026-12-17 codex + 2026-12-18 antigravity + 2026-12-18 codex

            runs_path = memory_dir / "metrics" / "runs.jsonl"
            self.assertTrue(runs_path.is_file())
            self.assertEqual(stat.S_IMODE(runs_path.stat().st_mode), 0o600)
            runs_1 = [json.loads(ln) for ln in runs_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(runs_1), 1)
            self.assertEqual(runs_1[0]["result"], "ok")

            # Run 2 on the SAME UTC date with updated counts for both harnesses.
            agy_session_2 = NormalizedSession(
                harness="antigravity",
                session_id="agy-conv-2",
                project_slug="alpha",
                cwd=str(projects_root / "alpha"),
                started_at="2026-12-18T18:00:00Z",
                user_messages=["Nope, wrong target.", "Stop doing that."],
                tool_calls=[],
                aborted_turns=0,
                audit_invocations=0,
                tool_errors=0,
            )
            batch_agy_2 = ScanBatch(
                harness="antigravity",
                sessions=[agy_session_1, agy_session_2],
                partial_discovery=False,
                warnings=[],
                projects_scanned=1,
            )
            batch_codex_2 = ScanBatch(
                harness="codex",
                sessions=[codex_session_1],
                partial_discovery=False,
                warnings=[],
                projects_scanned=2,
            )
            t2 = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)
            run_dream_scan(
                memory_dir=memory_dir,
                projects_root=projects_root,
                batches=[batch_agy_2, batch_codex_2],
                now_utc=t2,
            )
            rows_2 = [json.loads(ln) for ln in telemetry_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            keys_2 = [(r["date"], r["harness"]) for r in rows_2]
            self.assertEqual(len(keys_2), len(set(keys_2)))
            self.assertEqual(
                set(keys_2),
                {
                    ("2026-12-17", "codex"),
                    ("2026-12-18", "antigravity"),
                    ("2026-12-18", "codex"),
                },
            )
            by_key = {(r["date"], r["harness"]): r for r in rows_2}
            self.assertEqual(by_key[("2026-12-18", "antigravity")]["conversations_scanned"], 2)
            self.assertEqual(by_key[("2026-12-18", "antigravity")]["corrections"], 3)
            self.assertEqual(by_key[("2026-12-18", "codex")]["projects_scanned"], 2)
            self.assertEqual(by_key[("2026-12-17", "codex")]["conversations_scanned"], 2)

            # Run 3: offline Antigravity partial_discovery=True with 0 sessions must NOT clobber earlier Antigravity row.
            batch_agy_offline = ScanBatch(
                harness="antigravity",
                sessions=[],
                partial_discovery=True,
                warnings=["LS unavailable"],
                projects_scanned=1,
            )
            t3 = datetime(2026, 12, 18, 23, 30, tzinfo=timezone.utc)
            run_dream_scan(
                memory_dir=memory_dir,
                projects_root=projects_root,
                batches=[batch_agy_offline, batch_codex_2],
                now_utc=t3,
            )
            rows_3 = [json.loads(ln) for ln in telemetry_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            by_key_3 = {(r["date"], r["harness"]): r for r in rows_3}
            self.assertEqual(by_key_3[("2026-12-18", "antigravity")]["conversations_scanned"], 2)
            self.assertEqual(by_key_3[("2026-12-18", "antigravity")]["corrections"], 3)

            runs_3 = [json.loads(ln) for ln in runs_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(runs_3), 3)

    def test_record_decision_add_eval_case_and_weekly_report_checks_all_pointer_caps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem = root / "memory"
            (mem / "metrics").mkdir(parents=True)
            (mem / "taste.md").write_text("# Taste\n- Keep diffs tight.\n", encoding="utf-8")

            # 1. record_decision redacts secrets and enforces valid actions.
            d1 = record_decision(
                memory_dir=mem,
                proposal_id="P1",
                action="approve",
                target="taste.md",
                reason="Approve rule; drop Bearer sk-proj-SecretDecisionKey1234567890",
                harness="codex",
            )
            self.assertEqual(d1["action"], "approve")
            self.assertEqual(d1["harness"], "codex")
            self.assertNotIn("sk-proj-", d1["reason"])
            self.assertIn("[REDACTED]", d1["reason"])

            record_decision(
                memory_dir=mem,
                proposal_id="P2",
                action="prune",
                target="facts.md",
                reason="Pruned stale fact",
                harness="antigravity",
            )
            record_decision(
                memory_dir=mem,
                proposal_id="P3",
                action="reject",
                target="skills/demo/SKILL.md",
                reason="Too verbose",
                harness="shared",
            )
            record_decision(
                memory_dir=mem,
                proposal_id="P4",
                action="benchmark",
                target="skills/audit-cap/SKILL.md",
                reason="Needs blind eval",
                harness="codex",
            )
            dec_path = mem / "metrics" / "decisions.jsonl"
            self.assertTrue(dec_path.is_file())
            self.assertEqual(stat.S_IMODE(dec_path.stat().st_mode), 0o600)

            with self.assertRaises(ValueError):
                record_decision(
                    memory_dir=mem,
                    proposal_id="P5",
                    action="silent_apply",
                    target="taste.md",
                    reason="invalid",
                )

            # 2. add_eval_case writes evals/cases/<slug>.md with 0600 perms, redacts secrets, and blocks traversal.
            case_path = add_eval_case(
                memory_dir=mem,
                slug="redact-bearer-leak",
                source_session="codex:sess-99",
                failure_summary="Emitted Authorization: Bearer SuperSecretTokenValue987654",
                expected_behavior="Replace credentials with [REDACTED].",
            )
            self.assertEqual(case_path, mem / "evals" / "cases" / "redact-bearer-leak.md")
            self.assertTrue(case_path.is_file())
            self.assertEqual(stat.S_IMODE(case_path.stat().st_mode), 0o600)
            case_text = case_path.read_text(encoding="utf-8")
            self.assertNotIn("SuperSecretTokenValue987654", case_text)
            self.assertIn("[REDACTED]", case_text)

            for bad_slug in ("../escape", "a/b", "a\\b", ".hidden", "foo..bar", "", "bad slug"):
                with self.assertRaises(ValueError):
                    add_eval_case(
                        memory_dir=mem,
                        slug=bad_slug,
                        source_session="s1",
                        failure_summary="fail",
                        expected_behavior="expect",
                    )

            # 3. generate_weekly_report checks Antigravity rule & Codex marker-block caps (ignoring surrounding user prose).
            agy_rule = root / "pstack-memory.md"
            write_standalone_pointer(agy_rule, mem)

            codex_agents = root / "AGENTS.md"
            large_user_prose = "# Personal Codex Rules\n\n" + ("- Always keep tests deterministic.\n" * 40)
            codex_agents.write_text(large_user_prose, encoding="utf-8")
            self.assertGreater(len(codex_agents.read_bytes()), POINTER_MAX_BYTES)
            upsert_marked_pointer(codex_agents, mem)

            # Populate prior 7d (Dec 5..8) high friction vs recent 7d (Dec 12..15) low friction + 1 corrupt line.
            tel_lines = []
            for d in range(5, 9):
                tel_lines.append(
                    json.dumps(
                        {
                            "date": f"2026-12-0{d}",
                            "harness": "antigravity",
                            "conversations_scanned": 2,
                            "corrections": 4,
                            "retry_loops": 2,
                            "tool_errors": 3,
                            "audit_spikes": 1,
                        }
                    )
                )
            tel_lines.append("{corrupt json line")
            for d in range(12, 16):
                tel_lines.append(
                    json.dumps(
                        {
                            "date": f"2026-12-{d}",
                            "harness": "codex",
                            "conversations_scanned": 2,
                            "corrections": 1,
                            "retry_loops": 0,
                            "tool_errors": 1,
                            "audit_spikes": 0,
                        }
                    )
                )
            (mem / "metrics" / "daily_telemetry.jsonl").write_text("\n".join(tel_lines) + "\n", encoding="utf-8")

            now_ref = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
            rep = generate_weekly_report(
                memory_dir=mem,
                weeks=1,
                pointer_paths=[agy_rule, codex_agents],
                now_utc=now_ref,
            )
            self.assertEqual(rep["verdict"], "IMPROVING")
            self.assertEqual(rep["telemetry"]["malformed_lines"], 1)
            self.assertEqual(rep["decisions"]["total"], 4)
            self.assertEqual(rep["decisions"]["acceptance_pct"], 50.0)
            self.assertEqual(rep["decisions"]["prune_pct"], 25.0)
            self.assertEqual(rep["hygiene"]["bloat_violations"], [])
            self.assertEqual(len(rep["hygiene"]["pointers"]), 2)
            for ptr_info in rep["hygiene"]["pointers"]:
                self.assertTrue(ptr_info["within_cap"])
                self.assertLessEqual(ptr_info["bytes"], POINTER_MAX_BYTES)

            expected_report_path = mem / "reports" / f"{rep['week_id']}.md"
            self.assertTrue(expected_report_path.is_file())
            self.assertEqual(stat.S_IMODE(expected_report_path.stat().st_mode), 0o600)
            report_md = expected_report_path.read_text(encoding="utf-8")
            self.assertIn("IMPROVING", report_md)
            self.assertIn("50.0%", report_md)
            self.assertIn("25.0%", report_md)

            # Bloating Codex marker block past 500 B must trigger bloat violation + REGRESSING (PRUNE)
            bloated_block = f"{MARKER_BEGIN}\n" + ("x" * 520) + f"\n{MARKER_END}\n"
            codex_agents.write_text(large_user_prose + "\n" + bloated_block, encoding="utf-8")
            rep_bloat = generate_weekly_report(
                memory_dir=mem,
                weeks=1,
                pointer_paths=[agy_rule, codex_agents],
                now_utc=now_ref,
            )
            self.assertEqual(rep_bloat["verdict"], "REGRESSING (PRUNE)")
            self.assertTrue(any("AGENTS.md" in v for v in rep_bloat["hygiene"]["bloat_violations"]))

    def test_symlink_refusal_and_end_to_end_adapter_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_root = root / "Projects"
            repo = projects_root / "demo"
            repo.mkdir(parents=True)
            mem = projects_root / ".pstack-evolve" / "memory"
            (mem / "metrics").mkdir(parents=True)

            # Codex rollout scanned via real CodexAdapter through run_dream_scan
            codex_home = root / "codex_home"
            bucket = codex_home / "sessions" / "2026" / "12" / "18"
            bucket.mkdir(parents=True)
            (bucket / "rollout-1.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "timestamp": "2026-12-18T08:00:00Z",
                                "type": "session_meta",
                                "payload": {"id": "c-1", "cwd": str(repo)},
                            }
                        ),
                        json.dumps(
                            {
                                "timestamp": "2026-12-18T08:01:00Z",
                                "type": "response_item",
                                "payload": {
                                    "type": "message",
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": "No, wrong file path!"}],
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            res = run_dream_scan(
                memory_dir=mem,
                projects_root=projects_root,
                harnesses="codex",
                since_hours=24,
                now_utc=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
                env={"CODEX_HOME": str(codex_home)},
                home=root,
            )
            self.assertEqual(res["totals"]["conversations"], 1)
            self.assertEqual(res["totals"]["corrections"], 1)

            # Symlinked memory_dir must be rejected fail-closed
            sym_mem = root / "sym_mem"
            os.symlink(mem, sym_mem)
            with self.assertRaises(ValueError):
                run_dream_scan(memory_dir=sym_mem, projects_root=projects_root, batches=[])
            with self.assertRaises(ValueError):
                record_decision(
                    memory_dir=sym_mem,
                    proposal_id="P1",
                    action="approve",
                    target="taste.md",
                    reason="test",
                )
            with self.assertRaises(ValueError):
                add_eval_case(
                    memory_dir=sym_mem,
                    slug="sym-test",
                    source_session="s1",
                    failure_summary="fail",
                    expected_behavior="expect",
                )
            with self.assertRaises(ValueError):
                generate_weekly_report(memory_dir=sym_mem)

            # Symlinked inbox.md, daily_telemetry.jsonl, decisions.jsonl, and eval case target must be rejected
            victim = root / "victim.txt"
            victim.write_text("SECRET_DO_NOT_TOUCH\n", encoding="utf-8")

            os.symlink(victim, mem / "inbox.md")
            with self.assertRaises(ValueError):
                run_dream_scan(memory_dir=mem, projects_root=projects_root, batches=[])
            (mem / "inbox.md").unlink()

            tel_file = mem / "metrics" / "daily_telemetry.jsonl"
            tel_file.unlink()
            os.symlink(victim, tel_file)
            with self.assertRaises(ValueError):
                run_dream_scan(
                    memory_dir=mem,
                    projects_root=projects_root,
                    batches=[
                        ScanBatch(harness="codex", sessions=[], partial_discovery=False, warnings=[])
                    ],
                )
            tel_file.unlink()

            os.symlink(victim, mem / "metrics" / "decisions.jsonl")
            with self.assertRaises(ValueError):
                record_decision(
                    memory_dir=mem,
                    proposal_id="P1",
                    action="approve",
                    target="taste.md",
                    reason="test",
                )
            (mem / "metrics" / "decisions.jsonl").unlink()

            (mem / "evals" / "cases").mkdir(parents=True)
            os.symlink(victim, mem / "evals" / "cases" / "sym-case.md")
            with self.assertRaises(ValueError):
                add_eval_case(
                    memory_dir=mem,
                    slug="sym-case",
                    source_session="s1",
                    failure_summary="fail",
                    expected_behavior="expect",
                    force=True,
                )
            self.assertEqual(victim.read_text(encoding="utf-8"), "SECRET_DO_NOT_TOUCH\n")

    def test_weekly_report_handles_empty_eval_curves_core_bloat_and_standalone_pointer_overflow(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem = root / "mem"
            (mem / "metrics").mkdir(parents=True)

            # Empty memory dir -> INSUFFICIENT DATA
            empty_rep = generate_weekly_report(
                memory_dir=mem,
                pointer_paths=[],
                now_utc=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(empty_rep["verdict"], "INSUFFICIENT DATA")

            # Standalone pointer > 500 B + bloated core file (> 80 lines) + OVERFIT_WARNING eval curve
            big_rule = root / "pstack-memory.md"
            big_rule.write_text("---\ntrigger: always_on\n---\n" + ("a" * 520) + "\n", encoding="utf-8")
            sym_ptr = root / "sym-pointer.md"
            os.symlink(big_rule, sym_ptr)

            (mem / "taste.md").write_text(
                "\n".join(f"- rule {i}" for i in range(90)) + "\n",
                encoding="utf-8",
            )
            eval_dir = mem / "evals" / "audit-cap"
            eval_dir.mkdir(parents=True)
            (eval_dir / "eval_log.tsv").write_text(
                "iter\tts\tsha\ttarget\thypothesis\tbytes_delta\tdev_pass_rate\tblind_verdict\twall_s\tgross_tokens\tdecision\treason\n"
                "0\t2026-12-18T00:00:00Z\taaa1111\tskills/audit-cap/SKILL.md\tbaseline\t0\t0.500\t-\t1.0\t100\tBASELINE\tbaseline\n"
                "1\t2026-12-18T00:01:00Z\tbbb2222\tskills/audit-cap/SKILL.md\tprune\t-40\t1.000\t-\t1.0\t90\tKEEP (PRUNE)\tpruned\n"
                "holdout\t2026-12-18T00:02:00Z\tbbb2222\tskills/audit-cap/SKILL.md\tholdout\t-40\t0.250\t-\t1.0\t90\tOVERFIT_WARNING\tholdout 1.000 -> 0.250\n",
                encoding="utf-8",
            )
            (mem / "metrics" / "decisions.jsonl").write_text(
                "{corrupt decision line\n"
                + json.dumps({"action": "approve", "proposal_id": "P1"})
                + "\n",
                encoding="utf-8",
            )

            rep = generate_weekly_report(
                memory_dir=mem,
                pointer_paths=[big_rule, sym_ptr],
                now_utc=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(rep["verdict"], "REGRESSING (PRUNE)")
            self.assertEqual(rep["decisions"]["malformed_lines"], 1)
            self.assertEqual(rep["decisions"]["total"], 1)
            self.assertEqual(len(rep["eval_curves"]), 1)
            self.assertTrue(rep["eval_curves"][0]["overfit_warning"])
            self.assertEqual(rep["eval_curves"][0]["net_bytes"], -40)
            self.assertTrue(any("taste.md" in v for v in rep["hygiene"]["bloat_violations"]))
            self.assertTrue(any("pstack-memory.md" in v for v in rep["hygiene"]["bloat_violations"]))
            self.assertTrue(any("sym-pointer.md" in v for v in rep["hygiene"]["bloat_violations"]))

    def test_append_routine_run_log_uses_env_home_for_default_and_tilde_xdg_state_home(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            host_sentinel = root / "host_sentinel"
            host_sentinel.mkdir()
            tmp_home = root / "tmp_home"
            tmp_home.mkdir()

            with mock.patch.dict(
                os.environ,
                {"HOME": str(host_sentinel), "XDG_STATE_HOME": str(host_sentinel / "xdg")},
            ):
                p_default = append_routine_run_log(
                    state_dir=None,
                    result="ok",
                    note="default-state",
                    env={"HOME": str(tmp_home)},
                )
                expected_default = (
                    tmp_home.resolve()
                    / ".local"
                    / "state"
                    / "eggbots"
                    / "pstack-evolve-dream"
                    / "runs.jsonl"
                )
                self.assertEqual(p_default, expected_default)
                self.assertTrue(p_default.is_file())
                self.assertEqual(stat.S_IMODE(p_default.stat().st_mode), 0o600)

                p_tilde = append_routine_run_log(
                    state_dir=None,
                    result="noop",
                    note="custom-tilde-state",
                    env={"HOME": str(tmp_home), "XDG_STATE_HOME": "~/custom_state"},
                )
                expected_tilde = (
                    tmp_home.resolve()
                    / "custom_state"
                    / "eggbots"
                    / "pstack-evolve-dream"
                    / "runs.jsonl"
                )
                self.assertEqual(p_tilde, expected_tilde)
                self.assertTrue(p_tilde.is_file())
                self.assertEqual(stat.S_IMODE(p_tilde.stat().st_mode), 0o600)

                p_tilde_root = append_routine_run_log(
                    state_dir=None,
                    result="ok",
                    note="tilde-only",
                    env={"HOME": str(tmp_home), "XDG_STATE_HOME": "~"},
                )
                expected_tilde_root = (
                    tmp_home.resolve() / "eggbots" / "pstack-evolve-dream" / "runs.jsonl"
                )
                self.assertEqual(p_tilde_root, expected_tilde_root)
                self.assertTrue(p_tilde_root.is_file())

            # Host sentinel home must remain untouched
            self.assertEqual(list(host_sentinel.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
