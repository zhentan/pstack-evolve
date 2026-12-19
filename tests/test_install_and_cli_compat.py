"""Tests for multi-harness installer and live Antigravity/Codex CLI compatibility."""

from __future__ import annotations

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

from core.pstack_evolve.pointer import MARKER_BEGIN, MARKER_END, POINTER_MAX_BYTES
from scripts.install import install_plugins

REPO_ROOT = Path(__file__).resolve().parents[1]


def _find_agy_bin() -> str | None:
    hit = shutil.which("agy")
    if hit:
        return hit
    fb = Path.home() / ".local" / "bin" / "agy"
    if fb.is_file() and os.access(fb, os.X_OK):
        return str(fb)
    return None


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


def _isolated_env(home_dir: Path) -> dict[str, str]:
    env = {
        "HOME": str(home_dir),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for key in ("LANG", "LC_ALL", "TERM"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


class TestInstallAndCliCompat(unittest.TestCase):
    def test_antigravity_atomic_install_validates_strict_and_upgrades_existing_pstack_evolve_in_place(
        self,
    ) -> None:
        agy_bin = _find_agy_bin()
        if agy_bin is None:
            self.skipTest("agy CLI binary not installed on host")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            gemini_cfg = fake_home / ".gemini" / "config"
            plugins_dir = gemini_cfg / "plugins"
            plugins_dir.mkdir(parents=True)

            config_json = gemini_cfg / "config.json"
            original_config = '{"custom": true, "sidecars": {}}\n'
            config_json.write_text(original_config, encoding="utf-8")

            # Seed legacy agy-pstack pstack-evolve install that must be upgraded cleanly.
            legacy_dir = plugins_dir / "pstack-evolve"
            legacy_dir.mkdir(parents=True)
            (legacy_dir / "plugin.json").write_text(
                json.dumps({"name": "pstack-evolve", "version": "0.0.1"}),
                encoding="utf-8",
            )
            (legacy_dir / "stale-legacy.txt").write_text("old\n", encoding="utf-8")

            res = install_plugins(
                harnesses=["antigravity"],
                plugins=["evolve", "audit-cap"],
                repo_root=REPO_ROOT,
                agy_plugins_dir=plugins_dir,
                validate=True,
                agy_bin=agy_bin,
                env=_isolated_env(fake_home),
                home=fake_home,
            )

            self.assertEqual(res["harnesses"], ["antigravity"])
            evolve_dst = plugins_dir / "pstack-evolve"
            audit_dst = plugins_dir / "pstack-audit-cap"
            self.assertTrue(evolve_dst.is_dir() and not evolve_dst.is_symlink())
            self.assertTrue(audit_dst.is_dir() and not audit_dst.is_symlink())
            self.assertFalse((evolve_dst / "stale-legacy.txt").exists())
            self.assertTrue((evolve_dst / "lib" / "pstack_evolve" / "cli.py").is_file())
            self.assertTrue((audit_dst / "skills" / "audit-cap" / "SKILL.md").is_file())
            self.assertEqual(list(gemini_cfg.glob(".pstack-*-staging-*")), [])
            self.assertEqual(list(plugins_dir.glob(".pstack-*-staging-*")), [])

            for installed in (evolve_dst, audit_dst):
                proc = subprocess.run(
                    [agy_bin, "plugin", "validate", str(installed), "--strict", "--json"],
                    env=_isolated_env(fake_home),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"agy plugin validate failed for {installed}: {proc.stdout}\n{proc.stderr}",
                )
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["findings"], [])

            self.assertEqual(config_json.read_text(encoding="utf-8"), original_config)

            # Owned-destination refusal against a foreign plugin directory.
            foreign_plugins_dir = root / "foreign_cfg" / "plugins"
            foreign_target = foreign_plugins_dir / "pstack-evolve"
            foreign_target.mkdir(parents=True)
            (foreign_target / "plugin.json").write_text(
                json.dumps({"name": "foreign-plugin", "version": "1.0.0"}),
                encoding="utf-8",
            )
            (foreign_target / "keep.txt").write_text("do-not-delete\n", encoding="utf-8")

            with self.assertRaises(ValueError):
                install_plugins(
                    harnesses=["antigravity"],
                    plugins=["evolve"],
                    repo_root=REPO_ROOT,
                    agy_plugins_dir=foreign_plugins_dir,
                    validate=True,
                    agy_bin=agy_bin,
                    env=_isolated_env(fake_home),
                    home=fake_home,
                )
            self.assertEqual((foreign_target / "keep.txt").read_text(encoding="utf-8"), "do-not-delete\n")

            # Symlink target refusal.
            sym_plugins_dir = root / "sym_cfg" / "plugins"
            sym_plugins_dir.mkdir(parents=True)
            real_target = root / "sym_real"
            real_target.mkdir()
            (sym_plugins_dir / "pstack-audit-cap").symlink_to(real_target)
            with self.assertRaises(ValueError):
                install_plugins(
                    harnesses=["antigravity"],
                    plugins=["audit-cap"],
                    repo_root=REPO_ROOT,
                    agy_plugins_dir=sym_plugins_dir,
                    validate=False,
                    env=_isolated_env(fake_home),
                    home=fake_home,
                )

            # Failed strict validation leaves existing installed copy untouched and leaves zero staging residue.
            bad_repo = root / "bad_repo"
            shutil.copytree(REPO_ROOT / "plugins", bad_repo / "plugins")
            bad_manifest = json.loads(
                (bad_repo / "plugins" / "evolve" / "plugin.json").read_text(encoding="utf-8")
            )
            bad_manifest["unknownInvalidField"] = True
            (bad_repo / "plugins" / "evolve" / "plugin.json").write_text(
                json.dumps(bad_manifest), encoding="utf-8"
            )
            (evolve_dst / "sentinel.txt").write_text("still-here\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                install_plugins(
                    harnesses=["antigravity"],
                    plugins=["evolve"],
                    repo_root=bad_repo,
                    agy_plugins_dir=plugins_dir,
                    validate=True,
                    agy_bin=agy_bin,
                    env=_isolated_env(fake_home),
                    home=fake_home,
                    verify_bundle=False,
                )
            self.assertEqual((evolve_dst / "sentinel.txt").read_text(encoding="utf-8"), "still-here\n")
            self.assertEqual(list(gemini_cfg.glob(".pstack-*-staging-*")), [])

    def test_codex_marketplace_install_live_in_isolated_codex_home(self) -> None:
        real_codex = _find_real_codex_bin()
        if real_codex is None:
            self.skipTest("real codex CLI binary not installed on host")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            codex_home = root / "codex_home"
            codex_home.mkdir(mode=0o700)
            bin_dir = root / "bin"
            memory_dir = root / "Projects" / ".pstack-evolve" / "memory"

            auth_json = codex_home / "auth.json"
            auth_payload = '{"auth_mode": "test-isolated"}\n'
            auth_json.write_text(auth_payload, encoding="utf-8")
            auth_json.chmod(0o600)

            agents_md = codex_home / "AGENTS.md"
            agents_md.write_bytes(b"# Existing Codex Rules\nKeep diffs small.")
            agents_md.chmod(0o640)

            # Inject a failing codex-account wrapper earlier on PATH and omit codex_bin to verify shim skip.
            shim_path_dir = root / "shim_bin"
            shim_path_dir.mkdir()
            codex_account_target = shim_path_dir / "codex-account"
            codex_account_target.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            codex_account_target.chmod(0o755)
            (shim_path_dir / "codex").symlink_to(codex_account_target)

            env = _isolated_env(fake_home)
            env["PATH"] = f"{shim_path_dir}{os.pathsep}{env['PATH']}"
            res = install_plugins(
                harnesses=["codex"],
                plugins=["evolve", "audit-cap"],
                repo_root=REPO_ROOT,
                codex_home=codex_home,
                bin_dir=bin_dir,
                write_pointer=True,
                memory_dir=memory_dir,
                env=env,
                home=fake_home,
            )
            self.assertEqual(res["codex"]["codex_bin"], str(Path(real_codex).resolve()))

            evolve_cache = codex_home / "plugins" / "cache" / "pstack-evolve" / "evolve"
            audit_cache = codex_home / "plugins" / "cache" / "pstack-evolve" / "audit-cap"
            self.assertTrue(any(evolve_cache.glob("*/.codex-plugin/plugin.json")))
            self.assertTrue(any(evolve_cache.glob("*/lib/pstack_evolve/cli.py")))
            self.assertTrue(any(audit_cache.glob("*/.codex-plugin/plugin.json")))
            self.assertTrue(any(audit_cache.glob("*/skills/audit-cap/SKILL.md")))

            config_toml = (codex_home / "config.toml").read_text(encoding="utf-8")
            self.assertIn("pstack-evolve", config_toml)
            self.assertIn("evolve@pstack-evolve", config_toml)
            self.assertIn("audit-cap@pstack-evolve", config_toml)
            self.assertEqual(auth_json.read_text(encoding="utf-8"), auth_payload)

            # Pointer preserved existing AGENTS.md prose and file mode, within <=500 B cap.
            agents_text = agents_md.read_text(encoding="utf-8")
            self.assertIn("# Existing Codex Rules", agents_text)
            self.assertIn("Keep diffs small.", agents_text)
            self.assertEqual(agents_text.count(MARKER_BEGIN), 1)
            self.assertEqual(agents_text.count(MARKER_END), 1)
            self.assertNotIn("audit-cap", agents_text)
            self.assertEqual(stat.S_IMODE(agents_md.stat().st_mode), 0o640)
            self.assertLessEqual(res["pointers"][0]["bytes"], POINTER_MAX_BYTES)

            # Wrapper shim works and has 0755 permissions.
            shim = bin_dir / "pstack-evolve"
            self.assertTrue(shim.is_file())
            self.assertEqual(stat.S_IMODE(shim.stat().st_mode), 0o755)
            shim_help = subprocess.run(
                [str(shim), "--help"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(shim_help.returncode, 0, shim_help.stderr)
            self.assertIn("pstack-evolve", shim_help.stdout)

            # Re-running Codex install is idempotent.
            res2 = install_plugins(
                harnesses=["codex"],
                plugins=["evolve", "audit-cap"],
                repo_root=REPO_ROOT,
                codex_home=codex_home,
                bin_dir=bin_dir,
                write_pointer=True,
                memory_dir=memory_dir,
                codex_bin=real_codex,
                env=env,
                home=fake_home,
            )
            self.assertEqual(agents_md.read_text(encoding="utf-8"), agents_text)
            self.assertFalse(res2["pointers"][0]["changed"])

    def test_dual_harness_all_enables_single_scheduler_by_default(self) -> None:
        agy_bin = _find_agy_bin()
        real_codex = _find_real_codex_bin()
        if agy_bin is None or real_codex is None:
            self.skipTest("both agy and real codex CLI binaries are required")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home1 = root / "home1"
            home1.mkdir()
            agy_plugins1 = home1 / ".gemini" / "config" / "plugins"
            codex_home1 = root / "codex_home1"
            codex_home1.mkdir(mode=0o700)
            projects_root1 = home1 / "Projects"
            memory_dir1 = projects_root1 / ".pstack-evolve" / "memory"

            res1 = install_plugins(
                harnesses=["antigravity", "codex"],
                plugins=["evolve", "audit-cap"],
                repo_root=REPO_ROOT,
                agy_plugins_dir=agy_plugins1,
                codex_home=codex_home1,
                write_pointer=True,
                write_schedule=True,
                memory_dir=memory_dir1,
                projects_root=projects_root1,
                validate=True,
                agy_bin=agy_bin,
                codex_bin=real_codex,
                env=_isolated_env(home1),
                home=home1,
            )

            sidecar_path1 = (
                home1 / ".gemini" / "config" / "sidecars" / "pstack-evolve-dream" / "sidecar.json"
            )
            systemd_dir1 = home1 / ".config" / "systemd" / "user"
            self.assertTrue(sidecar_path1.is_file())
            self.assertFalse((systemd_dir1 / "pstack-evolve-dream.service").exists())
            self.assertFalse((systemd_dir1 / "pstack-evolve-dream.timer").exists())
            self.assertEqual([s["harness"] for s in res1["schedules"]], ["antigravity"])
            self.assertFalse((home1 / ".gemini" / "config" / "config.json").exists())
            sidecar_text1 = sidecar_path1.read_text(encoding="utf-8")
            self.assertIn(str((agy_plugins1 / "pstack-evolve").resolve()), sidecar_text1)
            self.assertNotIn(str(codex_home1.resolve()), sidecar_text1)

            rule_path1 = home1 / ".gemini" / "config" / "rules" / "pstack-memory.md"
            self.assertTrue(rule_path1.is_file())
            self.assertEqual(stat.S_IMODE(rule_path1.stat().st_mode), 0o600)
            self.assertLessEqual(len(rule_path1.read_bytes()), POINTER_MAX_BYTES)
            self.assertTrue((codex_home1 / "AGENTS.md").is_file())

            # Explicit schedule_harness="codex" via CLI writes only Codex systemd units.
            home2 = root / "home2"
            home2.mkdir()
            agy_plugins2 = home2 / ".gemini" / "config" / "plugins"
            codex_home2 = root / "codex_home2"
            codex_home2.mkdir(mode=0o700)
            projects_root2 = home2 / "Projects"
            memory_dir2 = projects_root2 / ".pstack-evolve" / "memory"

            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "install.py"),
                    "--harness",
                    "all",
                    "--plugins",
                    "evolve,audit-cap",
                    "--agy-plugins-dir",
                    str(agy_plugins2),
                    "--codex-home",
                    str(codex_home2),
                    "--memory-dir",
                    str(memory_dir2),
                    "--projects-root",
                    str(projects_root2),
                    "--write-pointer",
                    "--write-schedule",
                    "--schedule-harness",
                    "codex",
                    "--agy-bin",
                    agy_bin,
                    "--codex-bin",
                    real_codex,
                ],
                env=_isolated_env(home2),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli_proc.returncode, 0, cli_proc.stderr)
            cli_data = json.loads(cli_proc.stdout)
            self.assertEqual([s["harness"] for s in cli_data["schedules"]], ["codex"])

            sidecar_path2 = (
                home2 / ".gemini" / "config" / "sidecars" / "pstack-evolve-dream" / "sidecar.json"
            )
            systemd_dir2 = home2 / ".config" / "systemd" / "user"
            service_file = systemd_dir2 / "pstack-evolve-dream.service"
            timer_file = systemd_dir2 / "pstack-evolve-dream.timer"
            self.assertFalse(sidecar_path2.exists())
            self.assertTrue(service_file.is_file())
            self.assertTrue(timer_file.is_file())
            service_text = service_file.read_text(encoding="utf-8")
            self.assertIn("PSTACK_EVOLVE_DREAM_RUN=1", service_text)
            self.assertIn(f"CODEX_HOME={codex_home2.resolve()}", service_text)
            self.assertNotIn("codex-account", service_text)
            codex_evolve_installed = Path(cli_data["codex"]["plugins"]["evolve"]["installedPath"]).resolve()
            self.assertIn(str(codex_evolve_installed / "lib" / "pstack_evolve" / "cli.py"), service_text)
            self.assertNotIn(str(agy_plugins2.resolve()), service_text)

            # audit-cap-only install refuses write_pointer / write_schedule (zero global bloat).
            with self.assertRaises(ValueError):
                install_plugins(
                    harnesses=["codex"],
                    plugins=["audit-cap"],
                    repo_root=REPO_ROOT,
                    codex_home=codex_home2,
                    write_pointer=True,
                    codex_bin=real_codex,
                    env=_isolated_env(home2),
                    home=home2,
                )

    def test_codex_env_codex_home_new_dir_and_symlink_never_fall_through_to_codex_account(
        self,
    ) -> None:
        real_codex = _find_real_codex_bin()
        if real_codex is None:
            self.skipTest("real codex CLI binary not installed on host")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()

            stub_profile = root / "stub_profile"
            stub_profile.mkdir(mode=0o700)
            (stub_profile / "SENTINEL.txt").write_text("untouched\n", encoding="utf-8")

            stub_bin = root / "stub_bin"
            stub_bin.mkdir()
            stub_cli = stub_bin / "codex-account"
            stub_cli.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "path" ]; then\n'
                f"  printf '%s\\n' {shlex.quote(str(stub_profile))}\n"
                "  exit 0\n"
                "fi\n"
                "exit 2\n",
                encoding="utf-8",
            )
            stub_cli.chmod(0o755)

            base_env = _isolated_env(fake_home)
            base_env["PATH"] = f"{stub_bin}{os.pathsep}{base_env['PATH']}"

            # 1. Not-yet-created CODEX_HOME directory must be created and used, never falling through to codex-account.
            new_codex_home = root / "unset_new_codex_home"
            self.assertFalse(new_codex_home.exists())
            env_new = {**base_env, "CODEX_HOME": str(new_codex_home)}
            res_new = install_plugins(
                harnesses=["codex"],
                plugins=["audit-cap"],
                repo_root=REPO_ROOT,
                codex_home=None,
                write_pointer=False,
                env=env_new,
                home=fake_home,
            )
            self.assertEqual(res_new["codex"]["codex_home"], str(new_codex_home.resolve()))
            self.assertEqual(res_new["codex"]["codex_home_source"], "env:CODEX_HOME")
            self.assertTrue(new_codex_home.is_dir())
            self.assertEqual(stat.S_IMODE(new_codex_home.stat().st_mode), 0o700)
            self.assertTrue(
                any(
                    (new_codex_home / "plugins" / "cache" / "pstack-evolve" / "audit-cap").glob(
                        "*/skills/audit-cap/SKILL.md"
                    )
                )
            )
            self.assertFalse((stub_profile / "plugins").exists())
            self.assertFalse((stub_profile / "config.toml").exists())
            self.assertFalse((stub_profile / "AGENTS.md").exists())
            self.assertEqual((stub_profile / "SENTINEL.txt").read_text(encoding="utf-8"), "untouched\n")

            # 2. Not-yet-created CODEX_HOME with write_pointer=True writes AGENTS.md there, not stub_profile.
            new_codex_home_ptr = root / "unset_new_codex_home_ptr"
            env_new_ptr = {**base_env, "CODEX_HOME": str(new_codex_home_ptr)}
            memory_dir = root / "Projects" / ".pstack-evolve" / "memory"
            res_ptr = install_plugins(
                harnesses=["codex"],
                plugins=["evolve"],
                repo_root=REPO_ROOT,
                codex_home=None,
                write_pointer=True,
                memory_dir=memory_dir,
                env=env_new_ptr,
                home=fake_home,
            )
            self.assertEqual(res_ptr["codex"]["codex_home"], str(new_codex_home_ptr.resolve()))
            self.assertEqual(res_ptr["codex"]["codex_home_source"], "env:CODEX_HOME")
            self.assertTrue((new_codex_home_ptr / "AGENTS.md").is_file())
            self.assertFalse((stub_profile / "AGENTS.md").exists())
            self.assertFalse((stub_profile / "plugins").exists())

            # 3. Symlinked CODEX_HOME must be rejected immediately rather than falling through to codex-account.
            sym_target = root / "sym_codex_target"
            sym_target.mkdir()
            sym_codex_home = root / "sym_codex_home"
            sym_codex_home.symlink_to(sym_target)
            env_sym = {**base_env, "CODEX_HOME": str(sym_codex_home)}
            with self.assertRaises(ValueError):
                install_plugins(
                    harnesses=["codex"],
                    plugins=["audit-cap"],
                    repo_root=REPO_ROOT,
                    codex_home=None,
                    write_pointer=False,
                    env=env_sym,
                    home=fake_home,
                )
            self.assertFalse((sym_target / "plugins").exists())
            self.assertFalse((stub_profile / "plugins").exists())
            self.assertFalse((stub_profile / "config.toml").exists())

            # 4. Control check: when CODEX_HOME is completely unset in env, stub codex-account IS used.
            res_unset = install_plugins(
                harnesses=["codex"],
                plugins=["audit-cap"],
                repo_root=REPO_ROOT,
                codex_home=None,
                write_pointer=False,
                env=base_env,
                home=fake_home,
            )
            self.assertEqual(res_unset["codex"]["codex_home"], str(stub_profile.resolve()))
            self.assertEqual(res_unset["codex"]["codex_home_source"], f"codex-account:{stub_profile.name}")

    def test_install_enable_auto_swarm_is_opt_in_and_validates_prerequisites(self) -> None:
        real_codex = _find_real_codex_bin()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            codex_home = root / "codex_home"
            codex_home.mkdir()
            base_env = _isolated_env(fake_home)
            codex_bin_arg = real_codex
            if codex_bin_arg is None:
                stub_dir = root / "bin"
                stub_dir.mkdir()
                stub = stub_dir / "codex"
                stub.write_text("#!/usr/bin/env sh\necho '{}'\n", encoding="utf-8")
                stub.chmod(0o755)
                codex_bin_arg = str(stub)

            # Default install does NOT write AGENTS.md auto block or [agents]
            res_default = install_plugins(
                harnesses=["codex"],
                plugins=["audit-cap"],
                repo_root=REPO_ROOT,
                codex_home=codex_home,
                codex_bin=codex_bin_arg,
                env=base_env,
                home=fake_home,
            )
            self.assertNotIn("codex_auto_orchestration", res_default)
            self.assertFalse((codex_home / "AGENTS.md").exists())

            # Rejects --codex-max-threads without --enable-auto-swarm, or missing audit-cap/codex
            with self.assertRaises(ValueError):
                install_plugins(
                    harnesses=["codex"],
                    plugins=["audit-cap"],
                    repo_root=REPO_ROOT,
                    codex_home=codex_home,
                    codex_bin=codex_bin_arg,
                    codex_max_threads=6,
                    env=base_env,
                    home=fake_home,
                )
            with self.assertRaises(ValueError):
                install_plugins(
                    harnesses=["codex"],
                    plugins=["evolve"],
                    repo_root=REPO_ROOT,
                    codex_home=codex_home,
                    codex_bin=codex_bin_arg,
                    enable_auto_swarm=True,
                    env=base_env,
                    home=fake_home,
                )

            # Opt-in --enable-auto-swarm writes AGENTS.md + [agents] cap in config.toml
            res_auto = install_plugins(
                harnesses=["codex"],
                plugins=["audit-cap"],
                repo_root=REPO_ROOT,
                codex_home=codex_home,
                codex_bin=codex_bin_arg,
                enable_auto_swarm=True,
                codex_max_threads=6,
                env=base_env,
                home=fake_home,
            )
            auto_info = res_auto["codex_auto_orchestration"]
            self.assertEqual(auto_info["max_threads"], 6)
            self.assertLessEqual(auto_info["agents_bytes"], 700)
            self.assertTrue((codex_home / "AGENTS.md").is_file())
            self.assertIn("BEGIN pstack-evolve-codex-auto", (codex_home / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertIn(
                "max_concurrent_threads_per_session = 6",
                (codex_home / "config.toml").read_text(encoding="utf-8"),
            )
            if real_codex is not None:
                check = subprocess.run(
                    [real_codex, "features", "list"],
                    env={**base_env, "CODEX_HOME": str(codex_home)},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(check.returncode, 0, f"codex failed to load updated config.toml: {check.stderr}")


if __name__ == "__main__":
    unittest.main()
