"""Unit tests for scripts/run_tests_guarded.py fail-closed zero-work CI guard."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPT = REPO_ROOT / "scripts" / "run_tests_guarded.py"


class TestZeroWorkGuard(unittest.TestCase):
    def _write_suite(self, directory: Path, body: str) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "test_sample.py").write_text(body, encoding="utf-8")

    def test_fails_closed_when_executed_below_min_executed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td) / "tests"
            self._write_suite(
                tdir,
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_one(self): self.assertTrue(True)\n",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--start-dir",
                    str(tdir),
                    "--min-executed",
                    "2",
                    "--quiet",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            data = json.loads(proc.stdout)
            self.assertFalse(data["ok"])
            self.assertEqual(data["executed"], 1)
            self.assertTrue(any("ZERO_WORK_VIOLATION" in v for v in data["violations"]))

    def test_blocks_unallowlisted_skips_and_allows_explicit_skip_reasons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td) / "tests"
            self._write_suite(
                tdir,
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n"
                "    def test_skip_cli(self): self.skipTest('CLI binary not installed on host')\n",
            )
            # Even with max-skips=1, missing allowlist MUST fail closed
            denied = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--start-dir",
                    str(tdir),
                    "--min-executed",
                    "1",
                    "--max-skips",
                    "1",
                    "--quiet",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(denied.returncode, 0)
            ddata = json.loads(denied.stdout)
            self.assertTrue(any("UNALLOWLISTED_SKIP" in v for v in ddata["violations"]))

            # With explicit allow-skip-substring AND executed >= min_executed -> passes
            allowed = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--start-dir",
                    str(tdir),
                    "--min-executed",
                    "1",
                    "--max-skips",
                    "1",
                    "--allow-skip-substring",
                    "CLI binary not installed",
                    "--quiet",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            adata = json.loads(allowed.stdout)
            self.assertTrue(adata["ok"])
            self.assertEqual(adata["executed"], 1)
            self.assertEqual(adata["skipped"], 1)

            # Counting skipped tests toward min_executed MUST NOT fool the guard
            too_few = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--start-dir",
                    str(tdir),
                    "--min-executed",
                    "2",
                    "--max-skips",
                    "1",
                    "--allow-skip-substring",
                    "CLI binary not installed",
                    "--quiet",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(too_few.returncode, 0)
            self.assertTrue(any("ZERO_WORK_VIOLATION" in v for v in json.loads(too_few.stdout)["violations"]))

    def test_empty_discovery_import_error_and_subtest_skip_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Empty discovery -> ZERO_WORK_VIOLATION
            empty_dir = root / "empty_tests"
            empty_dir.mkdir()
            empty_proc = subprocess.run(
                [sys.executable, str(GUARD_SCRIPT), "--start-dir", str(empty_dir), "--min-executed", "1", "--quiet", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(empty_proc.returncode, 0)
            edata = json.loads(empty_proc.stdout)
            self.assertEqual(edata["executed"], 0)
            self.assertTrue(any("ZERO_WORK_VIOLATION" in v for v in edata["violations"]))

            # 2. Broken import -> errors >= 1, fail closed
            bad_dir = root / "broken_tests"
            self._write_suite(bad_dir, "import nonexistent_module_xyz_12345\n")
            bad_proc = subprocess.run(
                [sys.executable, str(GUARD_SCRIPT), "--start-dir", str(bad_dir), "--min-executed", "1", "--quiet", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_proc.returncode, 0)
            bdata = json.loads(bad_proc.stdout)
            self.assertFalse(bdata["ok"])
            self.assertGreaterEqual(bdata["errors"], 1)

            # 3. SubTest skip still enforces skip allowlist without undercounting method execution
            sub_dir = root / "subtest_tests"
            self._write_suite(
                sub_dir,
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_multi(self):\n"
                "        with self.subTest(case='a'): self.assertTrue(True)\n"
                "        with self.subTest(case='b'): self.skipTest('CLI binary not installed')\n",
            )
            sub_proc = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--start-dir",
                    str(sub_dir),
                    "--min-executed",
                    "1",
                    "--max-skips",
                    "1",
                    "--allow-skip-substring",
                    "CLI binary not installed",
                    "--quiet",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub_proc.returncode, 0, sub_proc.stderr)
            sdata = json.loads(sub_proc.stdout)
            self.assertTrue(sdata["ok"])
            self.assertEqual(sdata["executed"], 1)
            self.assertEqual(sdata["skipped"], 1)


if __name__ == "__main__":
    unittest.main()
