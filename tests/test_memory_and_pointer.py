"""Tests for core.pstack_evolve secret redaction, pointer management, and memory repo init."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.pstack_evolve.memory import init_memory_repo
from core.pstack_evolve.pointer import (
    CODEX_AUTO_MARKER_BEGIN,
    CODEX_AUTO_MARKER_END,
    CODEX_AUTO_MAX_BYTES,
    MARKER_BEGIN,
    MARKER_END,
    POINTER_MAX_BYTES,
    atomic_write_text,
    render_codex_auto_block,
    render_pointer_body,
    upsert_marked_codex_auto,
    upsert_marked_pointer,
    write_standalone_pointer,
)
from core.pstack_evolve.redact import redact_secrets


class TestMemoryAndPointer(unittest.TestCase):
    def test_redact_secrets_strips_tokens_jwt_pem_csrf_and_auth_headers(self) -> None:
        sample = (
            "Authorization: Bearer sk-proj-Secret12345678901234567890 "
            "x-antigravity-csrf-token: abcdef123456 "
            "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
        )
        out = redact_secrets(sample)
        for leaked in ("sk-proj-", "abcdef123456", "ghp_1234"):
            self.assertNotIn(leaked, out)
        self.assertIn("[REDACTED]", out)

    def test_redact_secrets_covers_jwt_pem_url_creds_assignments_and_safe_prose(self) -> None:
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF1234567890"
        sample = (
            f"jwt={jwt} "
            "Authorization: Basic dXNlcjpzZWNyZXRwYXNzd29yZA== "
            "https://alice:hunter2secret@example.com/repo.git "
            "password='MySecretPassword99!' "
            "api_key=\"abc123def456ghi789\" "
            "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAB3NzaC1yc2EAAAADAQABAAAB\n-----END OPENSSH PRIVATE KEY----- "
            "run python3 -m unittest discover -s tests"
        )
        out = redact_secrets(sample)
        for leaked in (
            "eyJhbGci",
            "dXNlcjpzZWNyZXRwYXNzd29yZA==",
            "hunter2secret",
            "MySecretPassword99!",
            "abc123def456ghi789",
            "AAAAB3NzaC1yc2E",
        ):
            self.assertNotIn(leaked, out, f"Leaked secret: {leaked}")
        self.assertIn("https://alice:[REDACTED]@example.com/repo.git", out)
        self.assertIn("python3 -m unittest discover -s tests", out)

    def test_upsert_marked_pointer_preserves_user_prose_crlf_mode_and_refuses_symlink(self) -> None:
        # Review Focus #1: preserves surrounding prose, handles missing trailing newline & CRLF,
        # idempotent, <= 500 B block, refuses symlink
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = root / "AGENTS.md"
            agents.write_bytes(b"# My Rules\r\nKeep commits small.")
            agents.chmod(0o640)
            res1 = upsert_marked_pointer(agents, root / "mem")
            self.assertLessEqual(res1["block_bytes"], POINTER_MAX_BYTES)
            text1 = agents.read_text(encoding="utf-8")
            self.assertIn("# My Rules", text1)
            self.assertIn("Keep commits small.", text1)
            self.assertIn(b"# My Rules\r\nKeep commits small.\r\n", agents.read_bytes())
            self.assertEqual(stat.S_IMODE(agents.stat().st_mode), 0o640)
            res2 = upsert_marked_pointer(agents, root / "mem")
            self.assertFalse(res2["changed"])
            self.assertEqual(agents.read_text(encoding="utf-8"), text1)
            self.assertEqual(text1.count(MARKER_BEGIN), 1)
            self.assertEqual(text1.count(MARKER_END), 1)

            link = root / "link.md"
            link.symlink_to(agents)
            with self.assertRaises(ValueError):
                upsert_marked_pointer(link, root / "mem")

    def test_upsert_marked_pointer_updates_existing_block_and_rejects_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = root / "AGENTS.md"
            initial = (
                "# Header\n\n"
                f"{MARKER_BEGIN}\nstale pointer\n{MARKER_END}\n\n"
                "## Footer\nKeep this intact.\n"
            )
            agents.write_text(initial, encoding="utf-8")
            agents.chmod(0o600)

            res = upsert_marked_pointer(agents, root / "mem-new")
            self.assertTrue(res["changed"])
            self.assertLessEqual(res["block_bytes"], POINTER_MAX_BYTES)
            updated = agents.read_text(encoding="utf-8")
            self.assertIn("# Header\n\n", updated)
            self.assertIn("\n\n## Footer\nKeep this intact.\n", updated)
            self.assertNotIn("stale pointer", updated)
            self.assertIn("mem-new", updated)

            for bad_content in (
                f"{MARKER_BEGIN}\nunclosed\n",
                f"unopened\n{MARKER_END}\n",
                f"{MARKER_END}\nreversed\n{MARKER_BEGIN}\n",
                f"{MARKER_BEGIN}\na\n{MARKER_END}\n{MARKER_BEGIN}\nb\n{MARKER_END}\n",
                f"{MARKER_BEGIN}\n{MARKER_BEGIN}\na\n{MARKER_END}\n",
            ):
                bad = root / "bad.md"
                bad.write_text(bad_content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    upsert_marked_pointer(bad, root / "mem")
                self.assertEqual(bad.read_text(encoding="utf-8"), bad_content)

    def test_write_standalone_pointer_enforces_500b_and_0600(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pstack-memory.md"
            res = write_standalone_pointer(p, Path(td) / "mem")
            self.assertLessEqual(res["bytes"], POINTER_MAX_BYTES)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            content = p.read_text(encoding="utf-8")
            self.assertTrue(content.startswith("---\ntrigger: always_on\n---\n"))
            self.assertIn(str((Path(td) / "mem").resolve()), content)

            # Long memory_dir path that still fits via compact form, and one that exceeds 500 B raises
            too_long = Path(td) / ("x" * 450) / "mem"
            with self.assertRaises(ValueError):
                write_standalone_pointer(p, too_long)
            with self.assertRaises(ValueError):
                upsert_marked_pointer(Path(td) / "AGENTS.md", too_long)

    def test_atomic_write_text_refuses_symlink_ancestor_and_sets_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_dir = root / "real"
            real_dir.mkdir()
            link_dir = root / "link_dir"
            link_dir.symlink_to(real_dir)
            with self.assertRaises(ValueError):
                atomic_write_text(link_dir / "file.md", "hello\n", mode=0o600)

            dest = real_dir / "new.md"
            atomic_write_text(dest, "hello\n", mode=0o600)
            self.assertEqual(dest.read_text(encoding="utf-8"), "hello\n")
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)

    def test_render_pointer_body_is_concise_and_bounded(self) -> None:
        body = render_pointer_body(Path("/tmp/example-mem"))
        self.assertLessEqual(len(body.encode("utf-8")), POINTER_MAX_BYTES)
        self.assertIn("/tmp/example-mem", body)

    def test_init_memory_repo_is_idempotent_excludes_dotdirs_and_sets_0700(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "Projects"
            (proj / "alpha" / ".git").mkdir(parents=True)
            (proj / ".worktrees" / ".git").mkdir(parents=True)
            (proj / "plain-notes").mkdir(parents=True)
            mem = proj / ".pstack-evolve" / "memory"
            r1 = init_memory_repo(memory_dir=mem, projects_root=proj)
            self.assertTrue(r1["git_initialized"])
            self.assertTrue((mem / ".git").is_dir())
            self.assertTrue((mem / "projects" / "alpha.md").is_file())
            self.assertFalse((mem / "projects" / ".worktrees.md").exists())
            self.assertFalse((mem / "projects" / "plain-notes.md").exists())
            self.assertEqual(stat.S_IMODE(mem.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((mem / "me.md").stat().st_mode), 0o600)

            branch = subprocess.check_output(
                ["git", "-C", str(mem), "branch", "--show-current"], text=True
            ).strip()
            self.assertEqual(branch, "main")

            (mem / "me.md").write_text("custom\n", encoding="utf-8")
            (proj / "beta" / ".git").mkdir(parents=True)
            r2 = init_memory_repo(memory_dir=mem, projects_root=proj)
            self.assertFalse(r2["git_initialized"])
            self.assertEqual(r2["seeded_projects"], ["beta"])
            self.assertTrue((mem / "projects" / "beta.md").is_file())
            self.assertEqual((mem / "me.md").read_text(encoding="utf-8"), "custom\n")

            link_mem = Path(td) / "link_mem"
            link_mem.symlink_to(mem)
            with self.assertRaises(ValueError):
                init_memory_repo(memory_dir=link_mem, projects_root=proj)

    def test_upsert_marked_codex_auto_coexists_with_memory_pointer_and_enforces_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = root / "AGENTS.md"
            agents.write_bytes(b"# Existing\r\nKeep me.")
            agents.chmod(0o640)

            mem_res = upsert_marked_pointer(agents, root / "mem")
            self.assertTrue(mem_res["changed"])
            auto_res = upsert_marked_codex_auto(agents, max_threads=6)
            self.assertTrue(auto_res["changed"])
            self.assertEqual(auto_res["max_threads"], 6)
            self.assertLessEqual(auto_res["block_bytes"], CODEX_AUTO_MAX_BYTES)
            self.assertEqual(stat.S_IMODE(agents.stat().st_mode), 0o640)

            text = agents.read_text(encoding="utf-8")
            self.assertIn("# Existing", text)
            self.assertIn("Keep me.", text)
            self.assertIn(MARKER_BEGIN, text)
            self.assertIn(CODEX_AUTO_MARKER_BEGIN, text)
            self.assertIn(CODEX_AUTO_MARKER_END, text)
            self.assertIn("2-6 subagents", text)
            self.assertIn("Default to single-agent", text)
            self.assertIn("audit-cap:audit-cap", text)

            # Idempotent re-run & update max_threads without clobbering memory pointer
            auto_same = upsert_marked_codex_auto(agents, max_threads=6)
            self.assertFalse(auto_same["changed"])
            auto_upd = upsert_marked_codex_auto(agents, max_threads=8)
            self.assertTrue(auto_upd["changed"])
            updated = agents.read_text(encoding="utf-8")
            self.assertIn("2-8 subagents", updated)
            self.assertIn(MARKER_BEGIN, updated)
            self.assertEqual(updated.count(CODEX_AUTO_MARKER_BEGIN), 1)

            # Bounds validation
            for bad in (0, -1, 33, True, False, "6"):
                with self.assertRaises(ValueError):
                    render_codex_auto_block(bad)  # type: ignore[arg-type]

            link = root / "link.md"
            link.symlink_to(agents)
            with self.assertRaises(ValueError):
                upsert_marked_codex_auto(link, max_threads=6)


if __name__ == "__main__":
    unittest.main()
