"""Open-source release hygiene gate, documentation checks, and 3-arm Codex spec validation."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import docker_bench  # noqa: E402
from benchmarks.lib.common import lint_arm_blind_label  # noqa: E402
from core.pstack_evolve.adapters.codex import resolve_codex_home  # noqa: E402

_ALLOWED_HOME_USERS = frozenset(
    {"alice", "bob", "u", "user", "username", "linuxbrew", "bench", "runner"}
)
_ALLOWED_PLACEHOLDER_ACCOUNTS = frozenset({"work", "personal", "default", "example"})
_COMMON_CODE_IDENTIFIERS = frozenset(
    {"pro", "dev", "test", "main", "prod", "local", "home"}
)
_CODEX_FLAG_PROSE_STOPWORDS = frozenset({"or", "profile", "name", "wins", "is"})
_USER_HOME_LEAK_RE = re.compile(
    r"/(?:home|Users)/([A-Za-z][A-Za-z0-9._-]{0,31})(?=/|$|[\s\"'`,)])"
)
_CODEX_ACCOUNT_FLAG_RE = re.compile(
    r"(?:--codex-account(?:\s+|=)|[\"']codex_account[\"']\s*:\s*[\"']|\.codex-accounts/)([a-z][a-z0-9_-]{1,31})"
)


def _compile_profile_boundary_regex(profile: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(profile)}(?![A-Za-z0-9])")


def _resolve_active_profile_pattern(profile: str | None) -> re.Pattern[str] | None:
    if not profile:
        return None
    prof = profile.strip()
    if (
        len(prof) < 3
        or prof == ".codex"
        or prof in _ALLOWED_PLACEHOLDER_ACCOUNTS
        or prof in _COMMON_CODE_IDENTIFIERS
    ):
        return None
    return _compile_profile_boundary_regex(prof)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_sk_token", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)
_SYNTHETIC_TEST_MARKERS = ("Secret", "1234567890", "AAAAB3NzaC1yc2EAAAADAQABAAAB")
_REDACT_REGEX_ALLOWLIST_FILES = frozenset(
    {
        "core/pstack_evolve/redact.py",
        "plugins/evolve/lib/pstack_evolve/redact.py",
    }
)

_FORBIDDEN_SKIP_FLAG = "--dangerously-" + "skip-permissions"
_FORBIDDEN_BYPASS_FLAG = "--dangerously-" + "bypass-approvals-and-sandbox"
_FORBIDDEN_DANGEROUS_PREFIX = "--dangerously-"

_REQUIRED_PILOT_TASKS = (
    "pilot-01-ledger",
    "pilot-02-pipeline",
    "pilot-03-openrayneo-remote",
    "pilot-04-lark-scan",
)
_REQUIRED_CODEX_ARMS = ("codex-vanilla", "codex-audit-cap", "codex-pstack")


def _list_repo_files() -> list[Path]:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        check=True,
    )
    rel_paths = {
        raw.decode("utf-8")
        for raw in proc.stdout.split(b"\x00")
        if raw
    }
    rel_paths.update(
        {
            "README.md",
            "benchmarks/specs/codex-3arm-pilot.json",
            "tests/test_oss_release_hygiene.py",
        }
    )
    files: list[Path] = []
    for rel in sorted(rel_paths):
        cand = REPO_ROOT / rel
        if cand.is_file() and not cand.is_symlink():
            files.append(cand)
    return files


class TestOssReleaseHygiene(unittest.TestCase):
    def test_release_files_manifests_and_readme_docs_present(self) -> None:
        lic = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
        notice = (REPO_ROOT / "NOTICE").read_text(encoding="utf-8")
        self.assertIn("MIT License", lic)
        self.assertIn("cursor/plugins/pstack", notice)
        self.assertIn("lark-parser/lark", notice)
        self.assertIn("OpenRayneo", notice)

        mkt_path = REPO_ROOT / ".agents" / "plugins" / "marketplace.json"
        self.assertTrue(mkt_path.is_file(), f"Missing {mkt_path}")
        mkt = json.loads(mkt_path.read_text(encoding="utf-8"))
        self.assertEqual(mkt.get("name"), "pstack-evolve")
        by_name = {p["name"]: p for p in mkt.get("plugins", [])}
        self.assertEqual(set(by_name.keys()), {"evolve", "audit-cap"})

        for rel in (
            "plugins/evolve/plugin.json",
            "plugins/evolve/.codex-plugin/plugin.json",
            "plugins/evolve/lib/pstack_evolve/cli.py",
            "plugins/audit-cap/plugin.json",
            "plugins/audit-cap/.codex-plugin/plugin.json",
            "plugins/audit-cap/skills/audit-cap/SKILL.md",
        ):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing release artifact: {rel}")

        readme_path = REPO_ROOT / "README.md"
        readme = readme_path.read_text(encoding="utf-8")
        for required in (
            "codex plugin marketplace add zhentan/pstack-evolve",
            "codex plugin add evolve@pstack-evolve",
            "codex plugin add audit-cap@pstack-evolve",
            "scripts/install.py --harness antigravity",
            "--harness all",
            "/dream",
            "/evolve-skill",
            "codex-vanilla",
            "codex-audit-cap",
            "codex-pstack",
            "Bon99yun/pstack-codex",
            "benchmarks/specs/codex-3arm-pilot.json",
            "scripts/build_plugins.py --check",
            "unittest discover",
        ):
            self.assertIn(required, readme, f"README.md missing required section/command: {required!r}")

    def test_no_superpowers_planning_docs_in_repo(self) -> None:
        self.assertFalse(
            (REPO_ROOT / "docs" / "superpowers").exists(),
            "docs/superpowers/ planning artifacts must not exist in public repo",
        )
        for path in _list_repo_files():
            rel = path.relative_to(REPO_ROOT).as_posix()
            self.assertNotIn("docs/superpowers", rel)

    def test_no_personal_paths_profile_names_secrets_or_unsafe_flags_across_tracked_files(self) -> None:
        files = _list_repo_files()
        self.assertGreater(len(files), 20)

        # Dynamically discover host user and active non-example codex-account profile (never hardcode real names).
        host_users: set[str] = set()
        for cand_user in (Path.home().name, os.environ.get("USER", "")):
            u = cand_user.strip()
            if u and len(u) >= 3 and u not in _ALLOWED_HOME_USERS:
                host_users.add(u)

        active_profile: str | None = None
        active_profile_re: re.Pattern[str] | None = None
        clean_env = {"HOME": str(Path.home()), "PATH": os.environ.get("PATH", "")}
        _, codex_src = resolve_codex_home(env=clean_env, home=Path.home())
        if codex_src.startswith("codex-account:"):
            prof = codex_src.split(":", 1)[1].strip()
            active_profile_re = _resolve_active_profile_pattern(prof)
            if active_profile_re is not None:
                active_profile = prof

        home_leaks: list[tuple[str, str]] = []
        profile_leaks: list[tuple[str, str]] = []
        secret_leaks: list[tuple[str, str]] = []
        flag_leaks: list[tuple[str, str]] = []

        for path in files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            is_test_file = rel.startswith("tests/")
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue

            # 1. Personal /home/<user> and /Users/<user> paths
            for m in _USER_HOME_LEAK_RE.finditer(text):
                if m.group(1) not in _ALLOWED_HOME_USERS:
                    home_leaks.append((rel, m.group(0)))

            for u in host_users:
                for pat in (f"/home/{u}", f"/Users/{u}", f"~{u}"):
                    if pat in text:
                        home_leaks.append((rel, pat))

            # 2. Personal profile names
            if not is_test_file:
                for m in _CODEX_ACCOUNT_FLAG_RE.finditer(text):
                    acct = m.group(1)
                    if acct not in _ALLOWED_PLACEHOLDER_ACCOUNTS and acct not in _CODEX_FLAG_PROSE_STOPWORDS:
                        profile_leaks.append((rel, acct))

            if active_profile_re is not None and active_profile_re.search(text):
                profile_leaks.append((rel, f"active_profile_len={len(active_profile or '')}"))

            # 3. Real secret tokens
            for rule_name, pat in _SECRET_PATTERNS:
                for m in pat.finditer(text):
                    tok = m.group(0)
                    if (
                        rel in _REDACT_REGEX_ALLOWLIST_FILES
                        and rule_name == "pem_private_key"
                        and tok == "-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
                    ):
                        continue
                    if is_test_file:
                        # Synthetic fixtures inside tests/ must carry explicit synthetic markers.
                        window = text[m.start() : min(len(text), m.end() + 64)]
                        if any(marker in window for marker in _SYNTHETIC_TEST_MARKERS):
                            continue
                    secret_leaks.append((rel, f"{rule_name}:{tok[:10]}..."))

            # 4. Forbidden unsafe sandbox bypass flags
            for full_flag in (_FORBIDDEN_SKIP_FLAG, _FORBIDDEN_BYPASS_FLAG):
                if full_flag in text:
                    flag_leaks.append((rel, full_flag))
            if not is_test_file and _FORBIDDEN_DANGEROUS_PREFIX in text:
                flag_leaks.append((rel, _FORBIDDEN_DANGEROUS_PREFIX))

        self.assertEqual(home_leaks, [], f"Personal home path leaks detected: {home_leaks}")
        self.assertEqual(profile_leaks, [], f"Personal profile name leaks detected: {profile_leaks}")
        self.assertEqual(secret_leaks, [], f"Unredacted secret-like tokens detected: {secret_leaks}")
        self.assertEqual(flag_leaks, [], f"Forbidden unsafe sandbox bypass flags detected: {flag_leaks}")

    def test_codex_3arm_pilot_spec_schema_and_arm_blind_titles(self) -> None:
        spec_path = REPO_ROOT / "benchmarks" / "specs" / "codex-3arm-pilot.json"
        self.assertTrue(spec_path.is_file(), f"Missing {spec_path}")
        spec = json.loads(spec_path.read_text(encoding="utf-8"))

        self.assertIsInstance(spec, dict)
        defaults = spec.get("defaults")
        arms = spec.get("arms")
        self.assertIsInstance(defaults, dict)
        self.assertIsInstance(arms, list)
        self.assertEqual(len(arms), len(_REQUIRED_PILOT_TASKS) * len(_REQUIRED_CODEX_ARMS))

        seen_pairs: set[tuple[str, str]] = set()
        seen_run_ids: set[str] = set()
        seen_out_dirs: set[str] = set()

        for idx, item in enumerate(arms, start=1):
            merged = {**defaults, **item}
            task_id = str(merged.get("task_dir") or merged.get("task") or "")
            arm_label = str(merged.get("arm_label") or "")
            run_id = str(merged.get("run_id") or "")
            out_dir = str(merged.get("out_dir") or "")
            title = str(merged.get("title") or "")

            self.assertEqual(merged.get("runner"), "codex", f"Arm {idx} must use codex runner")
            self.assertIn(task_id, _REQUIRED_PILOT_TASKS)
            self.assertIn(arm_label, _REQUIRED_CODEX_ARMS)
            self.assertTrue(run_id)
            self.assertTrue(out_dir)
            self.assertNotIn((task_id, arm_label), seen_pairs)
            self.assertNotIn(run_id, seen_run_ids)
            self.assertNotIn(out_dir, seen_out_dirs)
            seen_pairs.add((task_id, arm_label))
            seen_run_ids.add(run_id)
            seen_out_dirs.add(out_dir)

            # Strict arm-blind title enforcement via docker_bench linter.
            self.assertRegex(title, rf"^Bench codex-3arm {re.escape(task_id)} — Run \d+$")
            self.assertEqual(
                lint_arm_blind_label(title),
                [],
                f"Arm-blind title leaked arm label: {title!r}",
            )

            if arm_label == "codex-vanilla":
                self.assertFalse(merged.get("codex_plugin_dirs"))
                self.assertFalse(merged.get("codex_marketplace_plugins"))
            elif arm_label == "codex-audit-cap":
                pdirs = merged.get("codex_plugin_dirs")
                self.assertEqual(pdirs, ["plugins/audit-cap"])
                self.assertTrue((REPO_ROOT / pdirs[0]).is_dir())
                self.assertEqual(merged.get("models_profile"), "zero-claude")
            elif arm_label == "codex-pstack":
                pinned_sha = str(merged.get("pinned_sha") or "").strip()
                self.assertTrue(pinned_sha, "codex-pstack arm must document pinned_sha")
                mkt_specs = merged.get("codex_marketplace_plugins")
                self.assertIsInstance(mkt_specs, list)
                self.assertEqual(len(mkt_specs), 1)
                src, ref, _ = docker_bench._parse_marketplace_spec(mkt_specs[0])
                self.assertEqual(src, "Bon99yun/pstack-codex")
                self.assertEqual(ref, pinned_sha)

        expected_pairs = {(t, a) for t in _REQUIRED_PILOT_TASKS for a in _REQUIRED_CODEX_ARMS}
        self.assertEqual(seen_pairs, expected_pairs)

        # Verify docker_bench.run_suite parses the spec cleanly without touching Docker.
        captured_calls: list[dict[str, object]] = []

        def fake_run_docker_arm(**kwargs: object) -> dict[str, object]:
            captured_calls.append(kwargs)
            return {
                "run_id": kwargs["run_id"],
                "arm": kwargs["arm_label"],
                "docker_exit_code": 0,
            }

        with mock.patch("benchmarks.docker_bench.run_docker_arm", side_effect=fake_run_docker_arm):
            suite_res = docker_bench.run_suite(
                spec_path,
                concurrency=2,
                repo_root=REPO_ROOT,
                require_codex_auth=False,
            )

        self.assertEqual(len(suite_res), 12)
        self.assertEqual(len(captured_calls), 12)
        for call_kw in captured_calls:
            self.assertEqual(lint_arm_blind_label(str(call_kw["title"])), [])

    def test_active_profile_boundary_matching_avoids_substring_false_positives(self) -> None:
        pat_pro = _compile_profile_boundary_regex("pro")
        for safe_text in ("profile", "projects", "repro", "pro1"):
            self.assertIsNone(pat_pro.search(safe_text), f"Unexpected substring match in {safe_text!r}")
        for leak_text in (
            "use pro account",
            "--codex-account pro",
            '{"codex_account": "pro"}',
            "/home/alice/.codex-accounts/pro/auth.json",
        ):
            self.assertIsNotNone(pat_pro.search(leak_text), f"Expected standalone match in {leak_text!r}")

        for skipped in ("pro", "dev", "test", "main", "prod", "local", "home", "work", ".codex", "ab"):
            self.assertIsNone(_resolve_active_profile_pattern(skipped))

        pat_custom = _resolve_active_profile_pattern("customacct")
        self.assertIsNotNone(pat_custom)
        assert pat_custom is not None
        self.assertIsNone(pat_custom.search("mycustomacct2"))
        self.assertIsNotNone(pat_custom.search("--codex-account customacct"))
        self.assertIsNotNone(_CODEX_ACCOUNT_FLAG_RE.search("--codex-account pro"))
        self.assertIsNotNone(_CODEX_ACCOUNT_FLAG_RE.search('{"codex_account": "dev"}'))

    def test_build_plugins_check_cli_exits_zero(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "build_plugins.py"), "--check"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        summary = json.loads(proc.stdout)
        self.assertTrue(summary["ok"])
        self.assertTrue(summary["check"])

    def test_version_parity_and_github_ci_cd_workflows(self) -> None:
        init_text = (REPO_ROOT / "core" / "pstack_evolve" / "__init__.py").read_text(encoding="utf-8")
        m = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
        self.assertIsNotNone(m)
        assert m is not None
        ver = m.group(1)
        self.assertRegex(ver, r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")

        for rel in (
            "core/manifests/evolve-agy.json",
            "core/manifests/evolve-codex.json",
            "core/manifests/audit-cap-agy.json",
            "core/manifests/audit-cap-codex.json",
            "plugins/evolve/plugin.json",
            "plugins/evolve/.codex-plugin/plugin.json",
            "plugins/audit-cap/plugin.json",
            "plugins/audit-cap/.codex-plugin/plugin.json",
        ):
            got = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8")).get("version")
            self.assertEqual(got, ver, f"Version mismatch in {rel}: {got!r} != {ver!r}")

        ci_yml = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        rel_yml = REPO_ROOT / ".github" / "workflows" / "release.yml"
        self.assertTrue(ci_yml.is_file(), "Missing .github/workflows/ci.yml")
        self.assertTrue(rel_yml.is_file(), "Missing .github/workflows/release.yml")

        ci_text = ci_yml.read_text(encoding="utf-8")
        self.assertIn("scripts/build_plugins.py --check", ci_text)
        self.assertIn("scripts/run_tests_guarded.py", ci_text)
        self.assertIn("--min-executed 70", ci_text)
        self.assertIn("--max-skips 4", ci_text)
        self.assertIn("contents: read", ci_text)

        rel_text = rel_yml.read_text(encoding="utf-8")
        self.assertIn("scripts/build_plugins.py --check", rel_text)
        self.assertIn("scripts/run_tests_guarded.py", rel_text)
        self.assertIn("--min-executed 70", rel_text)
        self.assertIn("--max-skips 4", rel_text)
        self.assertIn("if: github.ref == 'refs/heads/main'", rel_text)
        self.assertIn("gh release create", rel_text)
        self.assertIn("SHA256SUMS.txt", rel_text)


if __name__ == "__main__":
    unittest.main()
