"""TDD tests for /design-principles, /project-goals, and /empirical-research CLI & skills."""

from __future__ import annotations

import json
import os
import shutil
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
        subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
        return path

    def test_project_init_locate_mixed_scope_and_worktree_identity(self) -> None:
        from core.pstack_evolve.project_docs import init_project_docs, locate_project_docs

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = self._make_git_repo(root / "work" / "api")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            # Second distinct repo with identical basename MUST NOT collide in private scope (M3)
            other_api = self._make_git_repo(root / "oss" / "api")
            mem_dir = root / "memory"
            mem_dir.mkdir()

            # Linked worktree of `work/api` MUST share the same private slug (M3)
            wt = root / "worktrees" / "api-feature"
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "add", "-b", "feat/x", str(wt)],
                check=True,
                capture_output=True,
            )

            loc_main = locate_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="auto")
            loc_other = locate_project_docs(repo_dir=other_api, memory_dir=mem_dir, scope="auto")
            loc_wt = locate_project_docs(repo_dir=wt, memory_dir=mem_dir, scope="auto")
            self.assertTrue(loc_main["repo_slug"].startswith("api-"))
            self.assertNotEqual(loc_main["repo_slug"], loc_other["repo_slug"])
            self.assertEqual(loc_main["repo_slug"], loc_wt["repo_slug"])

            # Init private scope from main repo -> visible from linked worktree via auto
            priv = init_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="private", kind="all")
            self.assertEqual(priv["scope"], "private")
            self.assertEqual(len(priv["created"]), 2)
            p_path = Path(priv["principles_path"])
            g_path = Path(priv["goals_path"])
            self.assertEqual(p_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(g_path.stat().st_mode & 0o777, 0o600)
            self.assertFalse((repo / ".agents").exists())

            loc_wt_priv = locate_project_docs(repo_dir=wt, memory_dir=mem_dir, scope="auto")
            self.assertEqual(loc_wt_priv["scope"], "private")
            self.assertTrue(loc_wt_priv["principles_exists"])
            self.assertTrue(loc_wt_priv["goals_exists"])

            # Idempotent re-init does not overwrite edited content
            p_path.write_text("# Custom Principles\n- **P1:** Keep it real.\n", encoding="utf-8")
            priv2 = init_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="private", kind="all")
            self.assertEqual(priv2["created"], [])
            self.assertIn("Custom Principles", p_path.read_text(encoding="utf-8"))

            # If docs exist in BOTH repo and private scopes, scope="auto" MUST fail closed (M2)
            rep_init = init_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo", kind="all")
            self.assertEqual(rep_init["scope"], "repo")
            self.assertEqual(Path(rep_init["principles_path"]).stat().st_mode & 0o777, 0o644)
            with self.assertRaises(ValueError):
                locate_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="auto")

            # Explicit scope still succeeds
            self.assertEqual(locate_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")["scope"], "repo")
            self.assertEqual(locate_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="private")["scope"], "private")

    def test_project_check_rejects_empty_skeleton_and_checks_every_principle(self) -> None:
        from core.pstack_evolve.project_docs import check_project_docs, init_project_docs

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = self._make_git_repo(root / "acme-app")
            mem_dir = root / "memory"
            mem_dir.mkdir()

            init_res = init_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo", kind="all")
            p_path = Path(init_res["principles_path"])
            g_path = Path(init_res["goals_path"])

            # 1. Raw templates fail on placeholders AND empty fields
            bad = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")
            self.assertFalse(bad["ok"])
            self.assertTrue(any("placeholder" in issue["message"].lower() for issue in bad["issues"]))

            # 2. Stripping <!-- ... --> comments while leaving fields empty MUST STILL FAIL (M1)
            import re

            p_path.write_text(re.sub(r"<!--.*?-->", "", p_path.read_text(encoding="utf-8")), encoding="utf-8")
            g_path.write_text(re.sub(r"<!--.*?-->", "", g_path.read_text(encoding="utf-8")), encoding="utf-8")
            empty_chk = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")
            self.assertFalse(empty_chk["ok"], "Empty template skeleton must never pass project check")
            msgs = " ".join(i["message"].lower() for i in empty_chk["issues"])
            self.assertIn("tradeoff", msgs)
            self.assertIn("verify", msgs)

            # 3. Second principle missing Check clause fails even if P1 is valid (M1)
            p_path.write_text(
                "# Design Principles: acme-app\n\n"
                "## Principles\n"
                "- **P1 — Deterministic checks beat prose:** Prefer type checks and tests over prompt rules.\n"
                "  - **Trade-off:** When speed of writing prose vs. adding a script conflict, write the script.\n"
                "  - **Check:** Every recurring review comment has a corresponding lint or unit test.\n"
                "- **P2 — Fail closed on money moves:** Reject ambiguous ledger states.\n"
                "  - **Tradeoff:** Prefer rejecting a request over risking double settlement.\n",
                encoding="utf-8",
            )
            g_path.write_text(
                "# Project Goals: acme-app\n\n"
                "## North Star\n"
                "- **Outcome:** Zero broken checkouts across releases.\n"
                "- **Verify:** `pytest tests/e2e/test_checkout.py`\n\n"
                "## Subsystems\n"
                "### Payments\n"
                "- **Metric:** p95 settlement latency < 400ms, 0 double-charges.\n"
                "- **Verify:** `pytest tests/payments/test_idempotency.py`\n",
                encoding="utf-8",
            )
            p2_missing = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")
            self.assertFalse(p2_missing["ok"])
            self.assertTrue(any("P2" in issue["message"] and "Check" in issue["message"] for issue in p2_missing["issues"]))

            # 4. Adding P2 Check + Hard Invariants + Priority Order + eval log line makes everything pass
            p_path.write_text(
                p_path.read_text(encoding="utf-8")
                + "  - **Check:** Idempotency integration tests pass.\n\n"
                + "## Hard Invariants\n"
                + "- P99: Ledger balance conservation must be verified by CI tests on every commit.\n\n"
                + "## Principle Evals Log\n"
                + "- P1 guided PR #42 cleanly.\n",
                encoding="utf-8",
            )
            g_path.write_text(
                g_path.read_text(encoding="utf-8")
                + "\n## Priority Order\n"
                + "1. Funds safety > Latency > Feature breadth\n",
                encoding="utf-8",
            )
            good = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")
            self.assertTrue(good["ok"], f"Expected ok, got issues: {good['issues']}")
            self.assertEqual(good["issues"], [])

            # Empty Hard Invariants (or horizontal rule only) or Priority Order sections must fail closed
            bad_inv_text = p_path.read_text(encoding="utf-8").replace(
                "- P99: Ledger balance conservation must be verified by CI tests on every commit.",
                "---",
            )
            p_path.write_text(bad_inv_text, encoding="utf-8")
            bad_inv = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")
            self.assertFalse(bad_inv["ok"])
            self.assertTrue(any("Hard Invariants" in i["message"] for i in bad_inv["issues"]))
            p_path.write_text(
                bad_inv_text.replace("---\n", "- Never double-settle an escrow.\n"),
                encoding="utf-8",
            )

            bad_prio_text = g_path.read_text(encoding="utf-8").replace(
                "1. Funds safety > Latency > Feature breadth",
                "1. ",
            )
            g_path.write_text(bad_prio_text, encoding="utf-8")
            bad_prio = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo")
            self.assertFalse(bad_prio["ok"])
            self.assertTrue(any("Priority Order" in i["message"] for i in bad_prio["issues"]))
            g_path.write_text(
                bad_prio_text.replace("1. \n", "1. Funds safety > Latency\n"),
                encoding="utf-8",
            )

            # 5. Exceeding 80-line cap fails check
            p_path.write_text(p_path.read_text(encoding="utf-8") + ("\n- filler" * 85) + "\n", encoding="utf-8")
            over = check_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="repo", max_lines=80)
            self.assertFalse(over["ok"])
            self.assertTrue(any("80" in issue["message"] for issue in over["issues"]))

    def test_research_init_relative_refs_auto_guard_title_injection_and_symlinks(self) -> None:
        from core.pstack_evolve.project_docs import init_project_docs, init_research_brief

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = self._make_git_repo(root / "acme-app")
            mem_dir = root / "memory"
            mem_dir.mkdir()

            # Without anchor docs, scope="auto" MUST fail closed so it never pollutes a shared repo (M2)
            with self.assertRaises(ValueError):
                init_research_brief(repo_dir=repo, memory_dir=mem_dir, slug="probe", scope="auto")
            self.assertFalse((repo / ".agents").exists())

            # Explicit repo scope succeeds and writes repo-relative paths (M4 — zero local /tmp or /home leaks!)
            res = init_research_brief(
                repo_dir=repo,
                memory_dir=mem_dir,
                slug="sqlite-vs-postgres",
                scope="repo",
                title="Compare {{DATE}} vs {{GOALS_PATH}}",
            )
            brief = Path(res["brief_path"])
            self.assertTrue(brief.is_file())
            text = brief.read_text(encoding="utf-8")
            # Title tokens must NOT be re-expanded (L8)
            self.assertIn("# Empirical Research: Compare {{DATE}} vs {{GOALS_PATH}}", text)
            # Relative paths, NOT absolute local filesystem paths (M4)
            self.assertIn("`.agents/design-principles.md`", text)
            self.assertIn("`.agents/project-goals.md`", text)
            self.assertNotIn(str(root), text)

            # Whitespace-only title falls back to slug title (L8)
            res2 = init_research_brief(
                repo_dir=repo,
                memory_dir=mem_dir,
                slug="blank-title-probe",
                scope="repo",
                title="   \t  ",
            )
            self.assertIn("# Empirical Research: Blank Title Probe", Path(res2["brief_path"]).read_text(encoding="utf-8"))

            # Existence of .agents/research/ alone must NOT shadow later private principles/goals (M2)
            init_project_docs(repo_dir=repo, memory_dir=mem_dir, scope="private", kind="principles")
            res_priv = init_research_brief(
                repo_dir=repo,
                memory_dir=mem_dir,
                slug="after-private-init",
                scope="auto",
            )
            self.assertEqual(res_priv["scope"], "private")

            # Path traversal slugs rejected
            for bad_slug in ("../escape", "a/b", ".hidden", ""):
                with self.assertRaises(ValueError):
                    init_research_brief(repo_dir=repo, memory_dir=mem_dir, slug=bad_slug, scope="repo")

            # Symlinked .agents rejected in repo scope, but MUST NOT block explicit private scope (R6)
            repo2 = self._make_git_repo(root / "sym-app")
            outside = root / "outside"
            outside.mkdir()
            (repo2 / ".agents").symlink_to(outside)
            with self.assertRaises(ValueError):
                init_research_brief(repo_dir=repo2, memory_dir=mem_dir, slug="probe", scope="repo")
            priv_ok = init_research_brief(repo_dir=repo2, memory_dir=mem_dir, slug="probe-priv", scope="private")
            self.assertEqual(priv_ok["scope"], "private")

    def test_cli_project_subcommands_exit_codes_and_custom_templates(self) -> None:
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
                    "--templates-dir",
                    str(REPO_ROOT / "core" / "templates"),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
            init_data = json.loads(init_proc.stdout)
            self.assertEqual(init_data["scope"], "private")

            # Lint failure returns exit code 2 (distinct from runtime/arg error exit code 1) (L9)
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
            self.assertEqual(chk_bad.returncode, 2)
            self.assertFalse(json.loads(chk_bad.stdout)["ok"])

            # Invalid --max-lines runtime error returns exit code 1 (L9)
            chk_err = subprocess.run(
                [
                    sys.executable,
                    str(cli_py),
                    "project",
                    "check",
                    "--repo",
                    str(repo),
                    "--memory-dir",
                    str(mem_dir),
                    "--max-lines",
                    "5",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(chk_err.returncode, 1)

            # Research brief creation via CLI auto-resolves private scope from anchor docs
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
