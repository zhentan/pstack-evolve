"""TDD tests for /design-principles, /project-goals, and /empirical-research CLI & skills."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestProjectElementalSkills(unittest.TestCase):
    def _make_git_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
        return path

    def test_project_init_locate_and_scope_resolution(self) -> None:
        from core.pstack_evolve.project_docs import init_project_docs, locate_project_docs

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = self._make_git_repo(root / "demo-service")
            mem_dir = root / "memory"
            mem_dir.mkdir()

            # Auto defaults to repo scope when neither exists
            loc0 = locate_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="auto")
            self.assertEqual(loc0["scope"], "repo")
            self.assertEqual(loc0["repo_slug"], "demo-service")
            self.assertFalse(loc0["principles_exists"])
            self.assertFalse(loc0["goals_exists"])
            self.assertTrue(loc0["principles_path"].endswith("/.agents/design-principles.md"))
            self.assertTrue(loc0["goals_path"].endswith("/.agents/project-goals.md"))

            # Init private scope (safe for coworker repos)
            priv = init_project_docs(
                repo_dir=repo,
                memory_dir=mem_dir,
                scope="private",
                kind="all",
            )
            self.assertEqual(priv["scope"], "private")
            self.assertEqual(len(priv["created"]), 2)
            p_path = Path(priv["principles_path"])
            g_path = Path(priv["goals_path"])
            self.assertTrue(p_path.is_file())
            self.assertTrue(g_path.is_file())
            self.assertEqual(p_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(g_path.stat().st_mode & 0o777, 0o600)
            self.assertFalse((repo / ".agents").exists())

            # Auto now discovers existing private scope
            loc_priv = locate_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="auto")
            self.assertEqual(loc_priv["scope"], "private")
            self.assertTrue(loc_priv["principles_exists"])
            self.assertTrue(loc_priv["goals_exists"])

            # Idempotent re-init does not overwrite edited content
            p_path.write_text("# Custom Principles\n- **P1:** Keep it real.\n", encoding="utf-8")
            priv2 = init_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="private", kind="all")
            self.assertEqual(priv2["created"], [])
            self.assertIn("Custom Principles", p_path.read_text(encoding="utf-8"))

            # Explicit repo scope creates .agents/ files (0644) and auto prefers repo if present
            rep_init = init_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo", kind="all")
            self.assertEqual(rep_init["scope"], "repo")
            self.assertEqual(len(rep_init["created"]), 2)
            self.assertEqual(Path(rep_init["principles_path"]).stat().st_mode & 0o777, 0o644)
            loc_repo = locate_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="auto")
            self.assertEqual(loc_repo["scope"], "repo")

    def test_project_check_enforces_line_cap_placeholders_and_structure(self) -> None:
        from core.pstack_evolve.project_docs import check_project_docs, init_project_docs

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = self._make_git_repo(root / "acme-app")
            mem_dir = root / "memory"
            mem_dir.mkdir()

            # Fresh templates have HTML comment placeholders -> check must fail closed
            init_res = init_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo", kind="all")
            bad = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")
            self.assertFalse(bad["ok"])
            self.assertTrue(any("placeholder" in issue["message"].lower() for issue in bad["issues"]))

            # Write crisp, falsifiable principles and measurable subsystem goals -> check passes
            Path(init_res["principles_path"]).write_text(
                "# Design Principles: acme-app\n\n"
                "## Principles\n"
                "- **P1 — Deterministic checks beat prose:** Prefer type checks and tests over prompt rules.\n"
                "  - **Tradeoff:** When speed of writing prose vs. adding a script conflict, write the script.\n"
                "  - **Check:** Every recurring review comment has a corresponding lint or unit test.\n",
                encoding="utf-8",
            )
            Path(init_res["goals_path"]).write_text(
                "# Project Goals: acme-app\n\n"
                "## North Star\n"
                "- Zero broken checkouts across releases.\n"
                "  - **Verify:** `pytest tests/e2e/test_checkout.py`\n\n"
                "## Subsystems\n"
                "### Payments\n"
                "- **Metric:** p95 settlement latency < 400ms, 0 double-charges.\n"
                "- **Verify:** `pytest tests/payments/test_idempotency.py`\n",
                encoding="utf-8",
            )
            good = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")
            self.assertTrue(good["ok"], f"Expected ok, got issues: {good['issues']}")
            self.assertEqual(good["issues"], [])

            # Exceeding 80-line cap fails check
            bloated = Path(init_res["principles_path"]).read_text(encoding="utf-8") + ("\n- filler" * 85) + "\n"
            Path(init_res["principles_path"]).write_text(bloated, encoding="utf-8")
            over = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo", max_lines=80)
            self.assertFalse(over["ok"])
            self.assertTrue(any("80" in issue["message"] for issue in over["issues"]))

    def test_research_init_creates_brief_and_blocks_traversal_and_symlinks(self) -> None:
        from core.pstack_evolve.project_docs import init_research_brief

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = self._make_git_repo(root / "acme-app")
            mem_dir = root / "memory"
            mem_dir.mkdir()

            res = init_research_brief(
                repo_dir=repo,
                memory_dir=mem_dir,
                slug="sqlite-vs-postgres",
                scope="repo",
                title="Evaluate SQLite vs Postgres for escrow ledger",
            )
            brief = Path(res["brief_path"])
            self.assertTrue(brief.is_file())
            text = brief.read_text(encoding="utf-8")
            self.assertIn("Evaluate SQLite vs Postgres for escrow ledger", text)
            self.assertIn("design-principles.md", text)
            self.assertIn("project-goals.md", text)
            self.assertIn("BUILD", text)
            self.assertIn("ADAPT", text)
            self.assertIn("SKIP", text)

            # Path traversal slugs rejected
            for bad_slug in ("../escape", "a/b", ".hidden", ""):
                with self.assertRaises(ValueError):
                    init_research_brief(repo_dir=repo, memory_dir=mem_dir, slug=bad_slug, scope="repo")

            # Symlinked .agents rejected
            repo2 = self._make_git_repo(root / "sym-app")
            outside = root / "outside"
            outside.mkdir()
            (repo2 / ".agents").symlink_to(outside)
            with self.assertRaises(ValueError):
                init_research_brief(repo_dir=repo2, memory_dir=mem_dir, slug="probe", scope="repo")

    def test_cli_project_subcommands_end_to_end(self) -> None:
        cli_py = REPO_ROOT / "core" / "pstack_evolve" / "cli.py"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = self._make_git_repo(root / "cli-app")
            mem_dir = root / "memory"
            mem_dir.mkdir()
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}

            init_proc = subprocess.run(
                [
                    sys.executable,
                    str(cli_py),
                    "project",
                    "init",
                    "--repo",
                    str(repo),
                    "--memory-dir",
                    str(mem_dir),
                    "--scope",
                    "private",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
            init_data = json.loads(init_proc.stdout)
            self.assertEqual(init_data["scope"], "private")

            # Check on raw templates exits non-zero (unfilled placeholders)
            chk_bad = subprocess.run(
                [
                    sys.executable,
                    str(cli_py),
                    "project",
                    "check",
                    "--repo",
                    str(repo),
                    "--memory-dir",
                    str(mem_dir),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertNotEqual(chk_bad.returncode, 0)
            self.assertFalse(json.loads(chk_bad.stdout)["ok"])

            # Research brief creation via CLI
            res_proc = subprocess.run(
                [
                    sys.executable,
                    str(cli_py),
                    "project",
                    "research-init",
                    "--repo",
                    str(repo),
                    "--memory-dir",
                    str(mem_dir),
                    "--slug",
                    "queue-probe",
                    "--title",
                    "Queue backpressure probe",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(res_proc.returncode, 0, res_proc.stderr)
            res_data = json.loads(res_proc.stdout)
            self.assertEqual(res_data["scope"], "private")
            self.assertTrue(Path(res_data["brief_path"]).is_file())

    def test_isolated_bundled_plugin_cli_runs_project_subcommands_without_core(self) -> None:
        import shutil

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            isolated_plugin = root / "isolated_evolve"
            shutil.copytree(REPO_ROOT / "plugins" / "evolve", isolated_plugin)
            repo = self._make_git_repo(root / "standalone-app")
            mem_dir = root / "memory"
            mem_dir.mkdir()
            cli_py = isolated_plugin / "lib" / "pstack_evolve" / "cli.py"
            env = {
                "HOME": str(root),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            init_proc = subprocess.run(
                [sys.executable, str(cli_py), "project", "init", "--repo", str(repo), "--memory-dir", str(mem_dir)],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
            data = json.loads(init_proc.stdout)
            self.assertTrue(Path(data["principles_path"]).is_file())
            self.assertTrue(Path(data["goals_path"]).is_file())

            res_proc = subprocess.run(
                [
                    sys.executable,
                    str(cli_py),
                    "project",
                    "research-init",
                    "--repo",
                    str(repo),
                    "--memory-dir",
                    str(mem_dir),
                    "--slug",
                    "isolated-probe",
                ],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_proc.returncode, 0, res_proc.stderr)
            self.assertTrue(Path(json.loads(res_proc.stdout)["brief_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
