"""Tests for self-contained dual-manifest plugin bundling and canonical skills."""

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

from scripts.build_plugins import build_plugins

REPO_ROOT = Path(__file__).resolve().parents[1]

EVOLVE_SKILLS = (
    "memory-init",
    "memory-handoff",
    "taste",
    "dream",
    "dream-review",
    "evolve-skill",
    "design-principles",
    "project-goals",
    "empirical-research",
)

FORBIDDEN_SKILL_PATTERNS = (
    "~/.gemini/config/plugins/",
    "$HOME/.gemini/config/plugins/",
    "~/.codex/plugins/",
    "$HOME/.codex/plugins/",
    "--dangerously-" + "skip-permissions",
    "--dangerously-" + "bypass-approvals-and-sandbox",
    "--dangerously-",
)


def _parse_frontmatter(skill_md: Path) -> dict[str, str]:
    text = skill_md.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    if not m:
        raise AssertionError(f"Missing YAML frontmatter in {skill_md}")
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class TestBuildPlugins(unittest.TestCase):
    def test_build_plugins_check_detects_drift_and_validates_dual_manifests(self) -> None:
        res = build_plugins(repo_root=REPO_ROOT, check=True)
        self.assertTrue(res["ok"])

        mkt_path = REPO_ROOT / ".agents" / "plugins" / "marketplace.json"
        self.assertTrue(mkt_path.is_file(), f"Missing {mkt_path}")
        mkt = json.loads(mkt_path.read_text(encoding="utf-8"))
        self.assertEqual(mkt["name"], "pstack-evolve")
        by_name = {p["name"]: p for p in mkt["plugins"]}
        self.assertEqual(set(by_name.keys()), {"evolve", "audit-cap"})
        self.assertEqual(by_name["evolve"]["source"]["path"], "./plugins/evolve")
        self.assertEqual(by_name["audit-cap"]["source"]["path"], "./plugins/audit-cap")

        # Validate dual manifests for evolve and audit-cap
        evolve_dir = REPO_ROOT / "plugins" / "evolve"
        audit_dir = REPO_ROOT / "plugins" / "audit-cap"

        evolve_agy = json.loads((evolve_dir / "plugin.json").read_text(encoding="utf-8"))
        evolve_codex = json.loads(
            (evolve_dir / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        self.assertEqual(evolve_agy["name"], "pstack-evolve")
        self.assertEqual(evolve_codex["name"], "evolve")
        self.assertEqual(evolve_codex["skills"], "./skills/")
        self.assertTrue((evolve_dir / "assets" / "logo.svg").is_file())
        self.assertEqual(evolve_codex["interface"]["logo"], "./assets/logo.svg")
        self.assertEqual(evolve_codex["interface"]["composerIcon"], "./assets/logo.svg")

        audit_agy = json.loads((audit_dir / "plugin.json").read_text(encoding="utf-8"))
        audit_codex = json.loads(
            (audit_dir / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        self.assertEqual(audit_agy["name"], "pstack-audit-cap")
        self.assertEqual(audit_codex["name"], "audit-cap")
        self.assertEqual(audit_codex["skills"], "./skills/")
        self.assertTrue((audit_dir / "assets" / "logo.svg").is_file())
        self.assertEqual(audit_codex["interface"]["logo"], "./assets/logo.svg")
        self.assertEqual(audit_codex["interface"]["composerIcon"], "./assets/logo.svg")

        # No __pycache__ or .pyc inside generated plugin trees
        for plug_dir in (evolve_dir, audit_dir):
            self.assertEqual(list(plug_dir.rglob("__pycache__")), [])
            self.assertEqual(list(plug_dir.rglob("*.pyc")), [])

        # All 14 templates vendored into plugins/evolve/schema/templates/
        core_tpls = sorted(p.name for p in (REPO_ROOT / "core" / "templates").iterdir() if p.is_file())
        bundled_tpls = sorted(
            p.name for p in (evolve_dir / "schema" / "templates").iterdir() if p.is_file()
        )
        self.assertEqual(len(core_tpls), 14)
        self.assertEqual(bundled_tpls, core_tpls)

        # Verify evolve skills disable implicit invocation and avoid hardcoded plugin paths
        for skill in EVOLVE_SKILLS:
            skill_md = evolve_dir / "skills" / skill / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"Missing {skill_md}")
            fm = _parse_frontmatter(skill_md)
            self.assertEqual(fm.get("name"), skill)
            self.assertEqual(fm.get("disable-model-invocation"), "true")
            text = skill_md.read_text(encoding="utf-8")
            for bad in FORBIDDEN_SKILL_PATTERNS:
                self.assertNotIn(bad, text, f"Forbidden pattern {bad!r} in {skill_md}")

            openai_yaml = evolve_dir / "skills" / skill / "agents" / "openai.yaml"
            self.assertTrue(openai_yaml.is_file(), f"Missing {openai_yaml}")
            yaml_text = openai_yaml.read_text(encoding="utf-8")
            self.assertIn("allow_implicit_invocation: false", yaml_text)

        # Verify audit-cap skill allows implicit invocation and avoids hardcoded plugin paths
        audit_md = audit_dir / "skills" / "audit-cap" / "SKILL.md"
        self.assertTrue(audit_md.is_file(), f"Missing {audit_md}")
        audit_fm = _parse_frontmatter(audit_md)
        self.assertEqual(audit_fm.get("name"), "audit-cap")
        self.assertNotIn("disable-model-invocation", audit_fm)
        audit_text = audit_md.read_text(encoding="utf-8")
        for bad in FORBIDDEN_SKILL_PATTERNS:
            self.assertNotIn(bad, audit_text, f"Forbidden pattern {bad!r} in {audit_md}")
        audit_yaml = audit_dir / "skills" / "audit-cap" / "agents" / "openai.yaml"
        self.assertTrue(audit_yaml.is_file())
        self.assertIn("allow_implicit_invocation: true", audit_yaml.read_text(encoding="utf-8"))

        # Verify drift detection in an isolated repo copy
        with tempfile.TemporaryDirectory() as td:
            tmp_repo = Path(td) / "repo"
            for rel in ("core", "scripts", ".agents", "plugins"):
                shutil.copytree(REPO_ROOT / rel, tmp_repo / rel)
            self.assertTrue(build_plugins(repo_root=tmp_repo, check=True)["ok"])

            # Mutate generated file -> check=True must fail
            target_plug = tmp_repo / "plugins" / "evolve" / "plugin.json"
            target_plug.write_text(target_plug.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                build_plugins(repo_root=tmp_repo, check=True)

            cli_drift = subprocess.run(
                [sys.executable, str(tmp_repo / "scripts" / "build_plugins.py"), "--repo-root", str(tmp_repo), "--check"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(cli_drift.returncode, 0)

            # Rebuild restores clean check
            build_plugins(repo_root=tmp_repo, check=False)
            self.assertTrue(build_plugins(repo_root=tmp_repo, check=True)["ok"])

            # Extra stray file inside plugins/ -> check=True must fail
            (tmp_repo / "plugins" / "audit-cap" / "STRAY.txt").write_text("drift", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                build_plugins(repo_root=tmp_repo, check=True)

        # Optional live strict check with agy CLI if present
        agy_bin = shutil.which("agy")
        if agy_bin:
            for plug_dir in (evolve_dir, audit_dir):
                proc = subprocess.run(
                    [agy_bin, "plugin", "validate", str(plug_dir), "--strict", "--json"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"agy validate failed: {proc.stdout}\n{proc.stderr}")

    def test_isolated_plugin_cache_execution_without_core_parent(self) -> None:
        # Review Focus #5: Copy ONLY plugins/evolve/ into an isolated /tmp dir without core/ or PYTHONPATH.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            isolated_plugin = root / "codex_cache" / "pstack-evolve" / "evolve" / "0.1.0"
            shutil.copytree(REPO_ROOT / "plugins" / "evolve", isolated_plugin)

            home_dir = root / "home"
            projects_root = home_dir / "Projects"
            demo_repo = projects_root / "demo-app"
            (demo_repo / ".git").mkdir(parents=True)
            memory_dir = projects_root / ".pstack-evolve" / "memory"
            codex_home = root / "codex_home"
            rollout_dir = codex_home / "sessions" / "2026" / "12" / "17"
            rollout_dir.mkdir(parents=True)
            (rollout_dir / "rollout-2026-12-17T01-00-00-abc.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-17T01:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "sess-isolated-1", "cwd": str(demo_repo)},
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "timestamp": "2026-12-17T01:01:00Z",
                        "type": "event_msg",
                        "payload": {"type": "user_message", "message": "No, actually check demo-app tests."},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            cli_py = isolated_plugin / "lib" / "pstack_evolve" / "cli.py"
            self.assertTrue(cli_py.is_file())

            # Strip PYTHONPATH and exclude ~/.local/bin so no external shim or repo core/ is reachable.
            clean_path = os.pathsep.join(
                p for p in os.environ.get("PATH", "/usr/bin:/bin").split(os.pathsep)
                if ".local/bin" not in p
            )
            env = {
                "HOME": str(home_dir),
                "PATH": clean_path or "/usr/bin:/bin",
                "CODEX_HOME": str(codex_home),
                "PYTHONDONTWRITEBYTECODE": "1",
            }

            init_proc = subprocess.run(
                [
                    sys.executable,
                    str(cli_py),
                    "init",
                    "--memory-dir",
                    str(memory_dir),
                    "--projects-root",
                    str(projects_root),
                    "--write-pointer",
                    "--harnesses",
                    "codex",
                    "--codex-dir",
                    str(codex_home),
                    "--format",
                    "json",
                ],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
            init_data = json.loads(init_proc.stdout)
            self.assertTrue(init_data["git_initialized"])
            self.assertIn("demo-app", init_data["seeded_projects"])
            self.assertTrue((memory_dir / "taste.md").is_file())
            self.assertTrue((codex_home / "AGENTS.md").is_file())

            dream_proc = subprocess.run(
                [
                    sys.executable,
                    str(cli_py),
                    "dream",
                    "--memory-dir",
                    str(memory_dir),
                    "--projects-root",
                    str(projects_root),
                    "--harnesses",
                    "codex",
                    "--codex-dir",
                    str(codex_home),
                    "--hours",
                    "0",
                    "--format",
                    "json",
                ],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dream_proc.returncode, 0, dream_proc.stderr)
            dream_data = json.loads(dream_proc.stdout)
            self.assertEqual(dream_data["totals"]["conversations"], 1)
            self.assertEqual(dream_data["totals"]["corrections"], 1)

            report_proc = subprocess.run(
                [
                    sys.executable,
                    str(cli_py),
                    "report",
                    "--memory-dir",
                    str(memory_dir),
                    "--pointer-path",
                    str(codex_home / "AGENTS.md"),
                    "--format",
                    "json",
                ],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(report_proc.returncode, 0, report_proc.stderr)
            report_data = json.loads(report_proc.stdout)
            self.assertTrue(Path(report_data["report_path"]).is_file())
            self.assertTrue(report_data["hygiene"]["pointers"][0]["within_cap"])
            self.assertEqual(report_data["telemetry"]["recent"]["conversations"], 1)
            self.assertEqual(report_data["telemetry"]["recent"]["corrections"], 1)

    def test_audit_cap_skill_preserves_v211_invariants_and_cross_vendor_symmetry(self) -> None:
        skill_path = REPO_ROOT / "plugins" / "audit-cap" / "skills" / "audit-cap" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        low = text.lower()

        # Core v2.1.1 invariants
        self.assertIn("Round 1", text)
        self.assertIn("stdin", low)
        self.assertIn("live test", low)
        self.assertIn("Round 2", text)
        self.assertIn("invariant", low)
        self.assertIn("Loop-Exit Arbiter", text)
        self.assertIn("triage-only", low)
        self.assertIn("REAL_BLOCKER", text)
        self.assertIn("SYNTHETIC_LIMITATION", text)
        self.assertIn("Non-downgrade rule", text)
        self.assertIn("Anti-over-hardening guardrail", text)
        self.assertIn("Fast-exit on zero", text)
        self.assertIn("scoped", low)
        self.assertIn("post-Arbiter", text)
        self.assertIn("Not verified", text)
        self.assertIn("Residue", text)

        # Cross-vendor symmetry
        self.assertIn("agy -p", text)
        self.assertIn("claude -p", text)
        self.assertIn("codex exec -s read-only", text)

        # Zero hardcoded claude model slugs or unsafe bypass flags
        self.assertNotIn("claude-opus-", low)
        self.assertNotIn("claude-sonnet-", low)
        self.assertNotIn("--dangerously-" + "skip-permissions", text)
        self.assertNotIn("--dangerously-" + "bypass-approvals-and-sandbox", text)
        self.assertNotIn("--dangerously-", text)

    def test_build_plugins_allows_symlinked_ancestor_but_rejects_internal_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_parent = root / "private_var"
            real_repo = real_parent / "repo"
            for rel in ("core", "scripts", ".agents", "plugins"):
                shutil.copytree(REPO_ROOT / rel, real_repo / rel)

            sym_parent = root / "var_link"
            sym_parent.symlink_to(real_parent)
            repo_via_sym_ancestor = sym_parent / "repo"

            build_res = build_plugins(repo_root=repo_via_sym_ancestor, check=False)
            self.assertTrue(build_res["ok"])
            check_res = build_plugins(repo_root=repo_via_sym_ancestor, check=True)
            self.assertTrue(check_res["ok"])

            # A symlink inside the repository itself must still raise ValueError.
            outside = root / "outside"
            outside.mkdir()
            shutil.rmtree(real_repo / "plugins" / "evolve")
            (real_repo / "plugins" / "evolve").symlink_to(outside)
            with self.assertRaises(ValueError):
                build_plugins(repo_root=repo_via_sym_ancestor, check=False)


if __name__ == "__main__":
    unittest.main()
