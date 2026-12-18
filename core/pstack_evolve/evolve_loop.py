"""Generalized Karpathy-style eval-gated skill hill-climber (Mode A + Mode B, stdlib only)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

if __package__ in (None, ""):
    _pkg_parent = str(Path(__file__).resolve().parent.parent)
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    __package__ = "pstack_evolve"

from .adapters._common import read_existing_text_nofollow, resolve_home
from .adapters.codex import resolve_codex_home
from .pointer import atomic_write_text, ensure_dir_nofollow, reject_symlink_chain
from .redact import redact_secrets

EVAL_LOG_COLUMNS = (
    "iter",
    "ts",
    "sha",
    "target",
    "hypothesis",
    "bytes_delta",
    "dev_pass_rate",
    "blind_verdict",
    "wall_s",
    "gross_tokens",
    "decision",
    "reason",
)
EVAL_LOG_HEADER = "\t".join(EVAL_LOG_COLUMNS) + "\n"

DEFAULT_PROTECTED_EXACT_BRANCHES = frozenset({"main", "master", "dev", "develop", "trunk"})
DEFAULT_PROTECTED_BRANCH_PREFIXES = ("release/", "bench/")

VENDOR_BIN_MAP: dict[str, str] = {
    "codex": "codex",
    "agy": "agy",
    "antigravity": "agy",
    "gemini": "agy",
    "claude": "claude",
}
VENDOR_CROSS_ORDER: dict[str, tuple[str, ...]] = {
    "codex": ("agy", "claude"),
    "agy": ("codex", "claude"),
    "antigravity": ("codex", "claude"),
    "gemini": ("codex", "claude"),
    "claude": ("agy", "codex"),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return int(val)
    except (ValueError, TypeError):
        return 0


def _safe_float(val: Any) -> float:
    if isinstance(val, bool) or val is None:
        return 0.0
    try:
        return float(val)
    except (ValueError, TypeError):
        return 0.0


def _git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _git_head(repo_root: Path) -> str:
    proc = _git(repo_root, "rev-parse", "--verify", "HEAD", check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ValueError(f"repository has no valid HEAD commit: {repo_root}")
    return proc.stdout.strip()


def _git_branch(repo_root: Path) -> str:
    return _git(repo_root, "branch", "--show-current").stdout.strip()


def _is_protected_branch(branch: str) -> bool:
    if not branch or branch in DEFAULT_PROTECTED_EXACT_BRANCHES:
        return True
    return any(branch.startswith(p) for p in DEFAULT_PROTECTED_BRANCH_PREFIXES)


def _normalize_relative_segments(raw_str: str, label: str) -> list[str]:
    raw = str(raw_str or "").strip()
    if "\\" in raw or "\x00" in raw or raw.startswith("/"):
        raise ValueError(f"invalid relative {label}: {raw_str!r}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"invalid relative {label}: {raw_str!r}")
    return parts


def _normalize_rel(path_str: str) -> str:
    parts = _normalize_relative_segments(path_str, "target path")
    if not parts:
        raise ValueError(f"invalid relative target path: {path_str!r}")
    return "/".join(parts)


def _normalize_prefix(prefix: str) -> str:
    raw = str(prefix or "").strip()
    if not raw:
        return ""
    parts = _normalize_relative_segments(raw, "target_prefix")
    if not parts:
        raise ValueError(f"invalid relative target_prefix: {prefix!r}")
    return "/".join(parts) + "/"


def _matches_prefix(rel_path: str, prefix_norm: str) -> bool:
    if not prefix_norm:
        return True
    base = prefix_norm.rstrip("/")
    return rel_path == base or rel_path.startswith(base + "/")


def _resolve_repo_root(repo: Path) -> Path:
    expanded = Path(os.path.expanduser(str(repo)))
    if expanded.is_symlink():
        raise ValueError(f"refusing symlinked repo directory: {repo}")
    if not expanded.is_dir():
        raise FileNotFoundError(f"repository directory not found: {repo}")
    root = expanded.resolve()
    probe = _git(root, "rev-parse", "--is-inside-work-tree", check=False)
    if probe.returncode != 0 or probe.stdout.strip().lower() != "true":
        raise ValueError(f"not a git worktree: {repo}")
    return root


def _reject_rel_symlinks(root: Path, rel_path: str) -> Path:
    cur = root
    for part in rel_path.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"refusing symlink inside repository: {cur}")
    return cur


def _resolve_state_dir(state_dir: Path, *, create: bool = True) -> Path:
    expanded = Path(os.path.expanduser(str(state_dir)))
    if expanded.is_symlink():
        raise ValueError(f"refusing symlinked state_dir: {state_dir}")
    abs_path = Path(os.path.abspath(expanded))
    if create:
        ensure_dir_nofollow(abs_path, mode=0o700)
        return abs_path.resolve()
    if not abs_path.is_dir():
        raise FileNotFoundError(f"state_dir not found: {state_dir}")
    return abs_path.resolve()


def _parse_cmd(cmd: Sequence[str] | str) -> list[str]:
    if isinstance(cmd, str):
        parts = shlex.split(cmd)
        if not parts:
            raise ValueError("command string must not be empty")
        return parts
    parts = [str(x) for x in cmd if str(x)]
    if not parts:
        raise ValueError("command sequence must not be empty")
    if len(parts) == 1 and any(ch.isspace() for ch in parts[0]):
        split_parts = shlex.split(parts[0])
        if not split_parts:
            raise ValueError("command string must not be empty")
        return split_parts
    return parts


def _changed_paths(repo_root: Path) -> set[str]:
    changed: set[str] = set()
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        check=True,
    )
    tokens = proc.stdout.split(b"\x00")
    i = 0
    while i < len(tokens):
        rec = tokens[i]
        i += 1
        if len(rec) < 4:
            continue
        status = rec[:2].decode("utf-8", errors="replace")
        raw_path = rec[3:].decode("utf-8", errors="replace")
        if raw_path:
            changed.add(Path(raw_path).as_posix())
        if "R" in status or "C" in status:
            if i < len(tokens):
                orig = tokens[i].decode("utf-8", errors="replace")
                if orig:
                    changed.add(Path(orig).as_posix())
                i += 1

    for diff_args in (["diff", "--name-only", "-z"], ["diff", "--cached", "--name-only", "-z"]):
        dproc = subprocess.run(
            ["git", "-C", str(repo_root), *diff_args],
            capture_output=True,
            check=True,
        )
        for item in dproc.stdout.split(b"\x00"):
            if item:
                changed.add(Path(item.decode("utf-8", errors="replace")).as_posix())
    return changed


def _allowed_repo_extras(
    repo_root: Path,
    state_dir: Path | None = None,
    eval_dir: Path | None = None,
    include_untracked_eval_files: bool = False,
) -> set[str]:
    allowed: set[str] = set()
    if state_dir is not None:
        s_abs = state_dir.resolve()
        if s_abs == repo_root:
            raise ValueError("state_dir must not be the repository root")
        if repo_root in s_abs.parents:
            rel_s = s_abs.relative_to(repo_root).as_posix()
            allowed.add(f"{rel_s}/state.json")
            allowed.add(f"{rel_s}/eval_log.tsv")
    if eval_dir is not None:
        e_abs = eval_dir.resolve()
        if e_abs == repo_root or repo_root in e_abs.parents:
            allowed.add((e_abs / "eval_log.tsv").relative_to(repo_root).as_posix())
            if include_untracked_eval_files and e_abs.is_dir():
                rel_e = e_abs.relative_to(repo_root).as_posix()
                proc = subprocess.run(
                    ["git", "-C", str(repo_root), "ls-files", "--others", "-z", "--", rel_e],
                    capture_output=True,
                    check=True,
                )
                for item in proc.stdout.split(b"\x00"):
                    if item:
                        allowed.add(Path(item.decode("utf-8", errors="replace")).as_posix())
    return allowed


def check_single_file_lock(
    repo_root: Path,
    target_rel: str,
    *,
    target_prefix: str = "",
    allowed_extra: set[str] | None = None,
) -> None:
    """Fail closed if any file outside target_rel (and target_prefix) was touched."""
    target = _normalize_rel(target_rel)
    prefix_norm = _normalize_prefix(target_prefix)
    if prefix_norm and not _matches_prefix(target, prefix_norm):
        raise ValueError(
            f"target_file {target!r} is outside configured target_prefix {prefix_norm!r}"
        )

    allowed = {target} | (allowed_extra or set())
    changed = _changed_paths(repo_root)
    illegal = sorted(p for p in changed if p not in allowed)
    if illegal:
        outside_prefix = [p for p in illegal if prefix_norm and not _matches_prefix(p, prefix_norm)]
        if outside_prefix:
            raise RuntimeError(
                f"Single-file edit lock violated: unexpected path(s) {illegal} "
                f"outside --target-prefix {prefix_norm!r} (only {target!r} is allowlisted)."
            )
        raise RuntimeError(
            f"Single-file edit lock violated: unexpected modified/created path(s) {illegal} "
            f"(only {target!r} is allowlisted)."
        )


def _hash_eval_dir(eval_dir: Path) -> str:
    """Hash grader.md, cases/, and holdout_cases/ (excluding eval_log.tsv) to catch reward hacking."""
    digest = hashlib.sha256()
    for rel_root in ("grader.md", "cases", "holdout_cases"):
        target = eval_dir / rel_root
        if target.is_symlink():
            raise RuntimeError(f"Single-file edit lock violated: symlink found at {target}")
        if target.is_file():
            data = target.read_bytes()
            digest.update(f"F\0{rel_root}\0{len(data)}\0".encode("utf-8"))
            digest.update(data)
        elif target.is_dir():
            for dp, dnames, fnames in os.walk(target, followlinks=False):
                dnames.sort()
                fnames.sort()
                base = Path(dp)
                for dname in dnames:
                    if (base / dname).is_symlink():
                        raise RuntimeError(f"Single-file edit lock violated: symlink dir at {base / dname}")
                for fn in fnames:
                    fp = base / fn
                    if fp.is_symlink():
                        raise RuntimeError(f"Single-file edit lock violated: symlink at {fp}")
                    rel = fp.relative_to(eval_dir).as_posix()
                    data = fp.read_bytes()
                    digest.update(f"F\0{rel}\0{len(data)}\0".encode("utf-8"))
                    digest.update(data)
    return digest.hexdigest()


def _revert_repo_safely(
    repo_root: Path,
    incumbent_sha: str,
    *,
    preserve_untracked: set[str] | None = None,
    preserve_log_path: Path | None = None,
) -> None:
    """Hard-reset tracked files to incumbent_sha while preserving active eval_log.tsv/state files."""
    preserve = preserve_untracked or set()
    saved_log: str | None = None
    if preserve_log_path is not None:
        saved_log = read_existing_text_nofollow(preserve_log_path)

    _git(repo_root, "reset", "--hard", incumbent_sha)

    proc = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        check=True,
    )
    for rec in proc.stdout.split(b"\x00"):
        if not rec.startswith(b"?? "):
            continue
        rel = Path(rec[3:].decode("utf-8", errors="replace")).as_posix()
        if rel in preserve:
            continue
        full = repo_root / rel
        if full.is_symlink() or full.is_file():
            full.unlink(missing_ok=True)
        elif full.is_dir():
            shutil.rmtree(full, ignore_errors=True)

    if saved_log is not None and preserve_log_path is not None:
        atomic_write_text(preserve_log_path, saved_log, mode=0o600)


def _append_eval_log(log_path: Path, row: Mapping[str, Any]) -> None:
    dest = reject_symlink_chain(log_path)
    ensure_dir_nofollow(dest.parent, mode=0o700)
    existing = read_existing_text_nofollow(dest)
    buf: list[str] = []
    if existing is None or not existing.strip():
        buf.append(EVAL_LOG_HEADER)
    else:
        buf.append(existing if existing.endswith("\n") else existing + "\n")

    vals: list[str] = []
    for col in EVAL_LOG_COLUMNS:
        raw = str(row.get(col, "-")).replace("\t", " ").replace("\n", " ").strip()
        if col in ("hypothesis", "reason"):
            raw = redact_secrets(raw)
        vals.append(raw if raw else "-")
    buf.append("\t".join(vals) + "\n")
    atomic_write_text(dest, "".join(buf), mode=0o600)


def _parse_verdict_winner(verdict_text: str) -> str:
    """Extract 'X', 'Y', 'Tie', or '?' from a judge_verdict.md file."""
    patterns = (
        re.compile(r"\*\*Overall\s+winner\s*[:—–-]\s*(?:\*\*\s*)?\*{0,2}(X|Y|Tie)\b", re.IGNORECASE),
        re.compile(r"\*\*Overall\s+winner\*\*\s*[:—–-]\s*\*{0,2}(X|Y|Tie)\b", re.IGNORECASE),
        re.compile(r"###?\s*\d*\.?\s*Overall\s+winner\s*\n+\s*\*{0,2}(X|Y|Tie)\b", re.IGNORECASE),
        re.compile(r"^\s*(?:[-*]\s*)?Overall\s+winner\s*[:—–-]\s*\*{0,2}(X|Y|Tie)\b", re.IGNORECASE | re.MULTILINE),
        re.compile(r"\*\*Code\s+Quality\s*&\s*Correctness:\s*(?:\*\*\s*)?\*{0,2}(X|Y|Tie)\b", re.IGNORECASE),
        re.compile(r"##\s*1\.\s*Code\s+Quality\s*&\s*Correctness\s*[—–-]\s*\*{0,2}(X|Y|Tie)\b", re.IGNORECASE),
    )
    for pat in patterns:
        m = pat.search(verdict_text)
        if m:
            tok = m.group(1)
            return "Tie" if tok.lower() == "tie" else tok.upper()
    return "?"


def evaluate_gate(
    *,
    incumbent_rate: float,
    candidate_rate: float,
    regressions: int,
    bytes_delta: int,
    total_bytes_delta: int,
    max_step_bytes: int,
    max_total_bytes: int,
    cost_ratio: float,
    max_cost_ratio: float,
    blind_outcomes: list[str] | None = None,
) -> tuple[str, str]:
    """Return ('KEEP' | 'KEEP (PRUNE)' | 'REVERT', reason) using strict anti-bloat and anti-regression gates."""
    if regressions > 0:
        return "REVERT", f"deterministic/check regressions={regressions}"
    if bytes_delta > max_step_bytes:
        return "REVERT", f"step byte bloat {bytes_delta:+d} B > +{max_step_bytes} B"
    if total_bytes_delta > max_total_bytes:
        return "REVERT", f"cumulative byte bloat {total_bytes_delta:+d} B > +{max_total_bytes} B"
    if cost_ratio > max_cost_ratio:
        return "REVERT", f"cost ratio {cost_ratio:.2f}x > {max_cost_ratio:.2f}x"

    if blind_outcomes is not None:
        if any(o == "Loss" for o in blind_outcomes):
            return "REVERT", f"blind 3rd-vendor loss ({blind_outcomes})"
        has_win = any(o == "Winner" for o in blind_outcomes)
        all_tie = bool(blind_outcomes) and all(o == "Tie" for o in blind_outcomes)
        if candidate_rate < incumbent_rate - 1e-9:
            return "REVERT", f"holdout pass rate dropped {incumbent_rate:.3f} -> {candidate_rate:.3f}"
        if has_win:
            return ("KEEP (PRUNE)" if bytes_delta < 0 else "KEEP"), f"blind win ({blind_outcomes})"
        if all_tie and bytes_delta < 0:
            return "KEEP (PRUNE)", f"blind tie with byte pruning ({bytes_delta:+d} B)"
        if all_tie and cost_ratio <= 0.85:
            return "KEEP", f"blind tie with >=15% cost reduction ({cost_ratio:.2f}x)"
        return "REVERT", f"no blind win and no prune/cost win ({blind_outcomes})"

    if candidate_rate > incumbent_rate + 1e-9:
        return (
            ("KEEP (PRUNE)" if bytes_delta < 0 else "KEEP"),
            f"dev pass rate {incumbent_rate:.3f} -> {candidate_rate:.3f}",
        )
    if abs(candidate_rate - incumbent_rate) <= 1e-9:
        if bytes_delta < 0:
            return "KEEP (PRUNE)", f"equal pass rate {candidate_rate:.3f} with {bytes_delta:+d} B pruned"
        if cost_ratio <= 0.85:
            return "KEEP", f"equal pass rate {candidate_rate:.3f} with cost {cost_ratio:.2f}x"
    return "REVERT", f"no improvement ({incumbent_rate:.3f} -> {candidate_rate:.3f}, delta={bytes_delta:+d} B)"


def _locate_cli_bin(
    name: str,
    active_env: Mapping[str, str],
    home_dir: Path,
) -> str | None:
    path_env = active_env.get("PATH", "")
    for directory in path_env.split(os.pathsep) if path_env else []:
        if not directory:
            continue
        hit = shutil.which(name, path=directory)
        if not hit:
            continue
        try:
            resolved = Path(hit).resolve()
        except OSError:
            continue
        if resolved.is_file() and (name != "codex" or resolved.name != "codex-account"):
            return str(resolved)
    if name == "agy":
        fb = home_dir / ".local" / "bin" / "agy"
        if fb.is_file() and os.access(fb, os.X_OK):
            return str(fb)
    return None


def detect_available_cli_bins(
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> set[str]:
    """Detect available AI CLI binaries ('agy', 'codex', 'claude') without invoking them."""
    active_env = os.environ if env is None else env
    home_dir = resolve_home(home, active_env)
    return {
        name
        for name in ("agy", "codex", "claude")
        if _locate_cli_bin(name, active_env, home_dir) is not None
    }


def resolve_personal_grader(
    *,
    runner_vendor: str,
    grader_cmd: str | None = None,
    allow_same_vendor_grader: bool = False,
    available_bins: set[str] | None = None,
) -> dict[str, Any]:
    """Resolve Mode A personal eval grader, failing closed on single-vendor hosts unless overridden."""
    rv = str(runner_vendor or "").strip().lower()
    if not rv:
        raise ValueError("runner_vendor must be non-empty")

    bins = (
        {str(b).strip().lower() for b in available_bins if str(b).strip()}
        if available_bins is not None
        else detect_available_cli_bins()
    )

    if grader_cmd is not None and str(grader_cmd).strip():
        parsed = _parse_cmd(grader_cmd)
        return {
            "kind": "custom",
            "runner_vendor": rv,
            "grader_vendor": "custom",
            "binary": None,
            "cmd": parsed,
            "same_vendor_override": False,
        }

    cross_candidates = VENDOR_CROSS_ORDER.get(
        rv, tuple(b for b in ("agy", "codex", "claude") if b != rv)
    )
    for cand in cross_candidates:
        if cand in bins:
            return {
                "kind": "cross_vendor",
                "runner_vendor": rv,
                "grader_vendor": cand,
                "binary": cand,
                "cmd": None,
                "same_vendor_override": False,
            }

    if not allow_same_vendor_grader:
        needed = " or ".join(cross_candidates) if cross_candidates else "a 2nd-vendor CLI"
        raise RuntimeError(
            f"Mode A cross-vendor grading failed closed for runner_vendor={rv!r}: "
            f"requires {needed}, but available binaries are {sorted(bins)}. "
            "Pass --grader-cmd <cmd> to supply an external grader or "
            "--allow-same-vendor-grader to explicitly opt into same-vendor grading."
        )

    same_bin = VENDOR_BIN_MAP.get(rv, rv)
    if same_bin not in bins:
        raise RuntimeError(
            f"Mode A --allow-same-vendor-grader requested for runner_vendor={rv!r}, "
            f"but binary {same_bin!r} is unavailable (available={sorted(bins)}). "
            "Pass --grader-cmd <cmd> instead."
        )

    return {
        "kind": "same_vendor",
        "runner_vendor": rv,
        "grader_vendor": same_bin,
        "binary": same_bin,
        "cmd": None,
        "same_vendor_override": True,
    }


def _discover_cases(cases_dir: Path) -> list[Path]:
    if not cases_dir.is_dir() or cases_dir.is_symlink():
        return []
    out: list[Path] = []
    for d in sorted(cases_dir.iterdir()):
        if not d.is_dir() or d.is_symlink():
            continue
        inp = d / "input.md"
        if inp.is_file() and not inp.is_symlink():
            out.append(d)
    return out


def _evaluate_personal_suite(
    *,
    skill_path: Path,
    cases: Sequence[Path],
    grader_path: Path,
    runner_cmd: Sequence[str],
    grader_cmd: Sequence[str],
    runs_per_case: int,
) -> dict[str, Any]:
    total_checks = 0
    passed_checks = 0
    check_py_passes: dict[str, bool] = {}
    failures: list[dict[str, str]] = []
    total_wall = 0.0
    total_tokens = 0

    for case_dir in cases:
        case_id = case_dir.name
        case_check_ok = True
        for run_idx in range(1, runs_per_case + 1):
            with tempfile.TemporaryDirectory(prefix=f"evolve-case-{case_id}-") as td:
                td_path = Path(td)
                workdir = td_path / "work"
                workdir.mkdir()
                files_dir = case_dir / "files"
                if files_dir.is_dir() and not files_dir.is_symlink():
                    shutil.copytree(files_dir, workdir, dirs_exist_ok=True, symlinks=False)
                out_path = td_path / "output.md"

                # Runner env MUST NOT expose EVOLVE_GRADER_PATH or EVOLVE_CASE_DIR.
                runner_env = dict(os.environ)
                runner_env.pop("EVOLVE_GRADER_PATH", None)
                runner_env.pop("EVOLVE_CASE_DIR", None)
                runner_env.update(
                    {
                        "EVOLVE_SKILL_PATH": str(skill_path),
                        "EVOLVE_CASE_ID": case_id,
                        "EVOLVE_INPUT_PATH": str(case_dir / "input.md"),
                        "EVOLVE_WORKDIR": str(workdir),
                        "EVOLVE_OUTPUT_PATH": str(out_path),
                        "EVOLVE_RUN_INDEX": str(run_idx),
                    }
                )
                grader_env = dict(runner_env)
                grader_env.update(
                    {
                        "EVOLVE_CASE_DIR": str(case_dir),
                        "EVOLVE_GRADER_PATH": str(grader_path),
                    }
                )

                t0 = time.monotonic()
                rproc = subprocess.run(
                    _parse_cmd(runner_cmd),
                    cwd=str(workdir),
                    env=runner_env,
                    capture_output=True,
                    text=True,
                )
                elapsed = time.monotonic() - t0
                if rproc.returncode != 0:
                    raise RuntimeError(
                        f"runner failed on {case_id} (rc={rproc.returncode}): {rproc.stderr.strip()}"
                    )
                if not out_path.is_file():
                    out_path.write_text(rproc.stdout, encoding="utf-8")
                try:
                    rmeta = json.loads(rproc.stdout) if rproc.stdout.strip().startswith("{") else {}
                except json.JSONDecodeError:
                    rmeta = {}
                total_wall += float(rmeta.get("wall_s", elapsed))
                total_tokens += _safe_int(rmeta.get("gross_tokens", 0))

                check_py = case_dir / "check.py"
                if check_py.is_file() and not check_py.is_symlink():
                    cproc = subprocess.run(
                        [
                            sys.executable,
                            str(check_py),
                            "--output",
                            str(out_path),
                            "--workdir",
                            str(workdir),
                            "--case-dir",
                            str(case_dir),
                        ],
                        cwd=str(workdir),
                        capture_output=True,
                        text=True,
                    )
                    total_checks += 1
                    if cproc.returncode == 0:
                        passed_checks += 1
                    else:
                        case_check_ok = False
                        failures.append(
                            {
                                "case": case_id,
                                "check": "check.py",
                                "reason": (cproc.stderr or cproc.stdout or f"exit {cproc.returncode}").strip()[:200],
                            }
                        )

                gproc = subprocess.run(
                    _parse_cmd(grader_cmd),
                    cwd=str(workdir),
                    env=grader_env,
                    capture_output=True,
                    text=True,
                )
                if gproc.returncode != 0:
                    raise RuntimeError(
                        f"grader failed on {case_id} (rc={gproc.returncode}): {gproc.stderr.strip()}"
                    )
                try:
                    gdata = json.loads(gproc.stdout)
                except json.JSONDecodeError as exc:
                    raise RuntimeError(
                        f"grader returned invalid JSON on {case_id}: {gproc.stdout[:200]}"
                    ) from exc
                checks = gdata.get("checks")
                if not isinstance(checks, list) or not checks:
                    raise RuntimeError(f"grader returned no checks on {case_id}: {gproc.stdout[:200]}")
                for chk in checks:
                    total_checks += 1
                    if bool(chk.get("pass")):
                        passed_checks += 1
                    else:
                        failures.append(
                            {
                                "case": case_id,
                                "check": str(chk.get("id", "check")),
                                "reason": str(chk.get("reason", "failed"))[:200],
                            }
                        )
        if (case_dir / "check.py").is_file() and not (case_dir / "check.py").is_symlink():
            check_py_passes[case_id] = case_check_ok

    rate = (passed_checks / total_checks) if total_checks > 0 else 0.0
    return {
        "passed_checks": passed_checks,
        "total_checks": total_checks,
        "pass_rate": round(rate, 4),
        "check_py_passes": check_py_passes,
        "failures": failures,
        "wall_s": round(total_wall, 3),
        "gross_tokens": total_tokens,
    }


def _count_check_regressions(inc_checks: dict[str, bool], cand_checks: dict[str, bool]) -> int:
    return sum(1 for cid, was_ok in inc_checks.items() if was_ok and not cand_checks.get(cid, False))


def _infer_vendor_from_cmd(cmd: Sequence[str] | str) -> str | None:
    parsed = _parse_cmd(cmd)
    exe = Path(parsed[0]).name.lower()
    if exe.startswith("codex"):
        return "codex"
    if exe.startswith("agy"):
        return "agy"
    if exe.startswith("claude"):
        return "claude"
    return None


def _resolve_mode_a_commands(
    *,
    runner_vendor: str,
    proposer_cmd: Sequence[str] | str | None,
    runner_cmd: Sequence[str] | str | None,
    grader_cmd: Sequence[str] | str | None,
    allow_same_vendor_grader: bool,
    bins: set[str],
) -> tuple[list[str], list[str], list[str], dict[str, Any]]:
    rv = runner_vendor.strip().lower()
    if rv == "auto":
        inferred = _infer_vendor_from_cmd(runner_cmd) if runner_cmd else None
        if inferred:
            rv = inferred
        elif runner_cmd is not None:
            rv = "custom"
        else:
            rv = next((cand for cand in ("agy", "codex", "claude") if cand in bins), "")
            if not rv:
                raise RuntimeError(
                    "No supported Mode A runner CLI found (tried agy, codex, claude); pass --runner-cmd."
                )

    grader_str = (
        shlex.join([str(x) for x in grader_cmd])
        if isinstance(grader_cmd, Sequence) and not isinstance(grader_cmd, str)
        else grader_cmd
    )
    grader_info = resolve_personal_grader(
        runner_vendor=rv,
        grader_cmd=grader_str,
        allow_same_vendor_grader=allow_same_vendor_grader,
        available_bins=bins,
    )

    self_script = str(Path(__file__).resolve())
    eff_runner = (
        _parse_cmd(runner_cmd)
        if runner_cmd
        else [sys.executable, self_script, "_default-runner", "--vendor", VENDOR_BIN_MAP.get(rv, rv)]
    )
    eff_grader = (
        grader_info["cmd"]
        if grader_info["cmd"]
        else [sys.executable, self_script, "_default-grader", "--vendor", str(grader_info["grader_vendor"])]
    )
    if proposer_cmd:
        eff_proposer = _parse_cmd(proposer_cmd)
    else:
        prop_vendor = VENDOR_BIN_MAP.get(rv)
        if prop_vendor not in bins:
            prop_vendor = next((b for b in ("codex", "agy", "claude") if b in bins), None)
        if not prop_vendor:
            raise RuntimeError(
                f"No supported proposer CLI found in {sorted(bins)}; pass --proposer-cmd."
            )
        eff_proposer = [sys.executable, self_script, "_default-proposer", "--vendor", prop_vendor]
    return eff_proposer, eff_runner, eff_grader, grader_info


def _run_proposer_step(
    *,
    it: int,
    repo_root: Path,
    target_rel: str,
    skill_path: Path,
    incumbent_dev: Mapping[str, Any],
    eff_proposer: Sequence[str],
) -> tuple[str, str]:
    with tempfile.TemporaryDirectory(prefix="evolve-prop-") as ptd:
        feedback_path = Path(ptd) / "dev_feedback.json"
        feedback_path.write_text(
            json.dumps(
                {
                    "iter": it,
                    "dev_pass_rate": incumbent_dev["pass_rate"],
                    "failures": incumbent_dev["failures"],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env.update(
            {
                "EVOLVE_ITER": str(it),
                "EVOLVE_REPO_ROOT": str(repo_root),
                "EVOLVE_TARGET_FILE": target_rel,
                "EVOLVE_SKILL_PATH": str(skill_path),
                "EVOLVE_FEEDBACK_PATH": str(feedback_path),
            }
        )
        pproc = subprocess.run(eff_proposer, cwd=str(ptd), env=env, capture_output=True, text=True)
        if pproc.returncode != 0:
            raise RuntimeError(f"proposer failed on iter {it}: {pproc.stderr.strip()}")
        try:
            pdata = json.loads(pproc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"proposer returned invalid JSON on iter {it}: {pproc.stdout[:200]}"
            ) from exc
        hypothesis = redact_secrets(str(pdata.get("hypothesis") or f"iter-{it}").strip())
        new_content = pdata.get("content")
        if not isinstance(new_content, str) or not new_content.strip():
            raise RuntimeError(f"proposer returned empty content on iter {it}")
        return hypothesis, new_content


def run_personal_loop(
    *,
    repo_root: Path,
    target_file: str,
    eval_dir: Path,
    proposer_cmd: Sequence[str] | str | None = None,
    runner_cmd: Sequence[str] | str | None = None,
    grader_cmd: Sequence[str] | str | None = None,
    runner_vendor: str = "auto",
    allow_same_vendor_grader: bool = False,
    available_bins: set[str] | None = None,
    target_prefix: str = "",
    max_iters: int = 10,
    runs_per_case: int = 1,
    target_pass_rate: float = 0.95,
    max_step_bytes: int = 1024,
    max_total_bytes: int = 4096,
    max_cost_ratio: float = 1.25,
    max_consecutive_reverts: int = 3,
) -> dict[str, Any]:
    """Execute Mode A Karpathy keep-or-revert loop over a personal skill and eval suite."""
    if max_iters < 0:
        raise ValueError("max_iters must be >= 0")
    if runs_per_case < 1:
        raise ValueError("runs_per_case must be >= 1")

    repo_root = _resolve_repo_root(repo_root)
    eval_exp = Path(os.path.expanduser(str(eval_dir)))
    if eval_exp.is_symlink():
        raise ValueError(f"refusing symlinked eval_dir: {eval_dir}")
    eval_dir = eval_exp.resolve()

    target_rel = _normalize_rel(target_file)
    prefix_norm = _normalize_prefix(target_prefix)
    if prefix_norm and not _matches_prefix(target_rel, prefix_norm):
        raise ValueError(f"target_file {target_rel!r} must live under target_prefix {prefix_norm!r}")

    skill_path = _reject_rel_symlinks(repo_root, target_rel)
    if not skill_path.is_file():
        raise FileNotFoundError(f"target skill file not found: {skill_path}")

    bins = (
        {str(b).strip().lower() for b in available_bins if str(b).strip()}
        if available_bins is not None
        else detect_available_cli_bins()
    )
    eff_proposer, eff_runner, eff_grader, grader_info = _resolve_mode_a_commands(
        runner_vendor=runner_vendor,
        proposer_cmd=proposer_cmd,
        runner_cmd=runner_cmd,
        grader_cmd=grader_cmd,
        allow_same_vendor_grader=allow_same_vendor_grader,
        bins=bins,
    )

    dev_cases = _discover_cases(eval_dir / "cases")
    if not dev_cases:
        raise ValueError(f"no dev cases found under {eval_dir / 'cases'}")
    holdout_cases = _discover_cases(eval_dir / "holdout_cases")
    grader_path = eval_dir / "grader.md"
    if not grader_path.is_file() or grader_path.is_symlink():
        raise FileNotFoundError(f"missing or symlinked grader.md: {grader_path}")

    log_path = eval_dir / "eval_log.tsv"
    if log_path.is_symlink():
        raise ValueError(f"refusing symlinked eval_log.tsv: {log_path}")

    allowed_extra = _allowed_repo_extras(
        repo_root, eval_dir=eval_dir, include_untracked_eval_files=True
    )
    check_single_file_lock(repo_root, target_rel, target_prefix=prefix_norm, allowed_extra=allowed_extra)
    eval_dir_hash = _hash_eval_dir(eval_dir)
    baseline_sha = _git_head(repo_root)
    baseline_bytes = skill_path.stat().st_size
    incumbent_sha = baseline_sha
    incumbent_bytes = baseline_bytes

    baseline_dev = _evaluate_personal_suite(
        skill_path=skill_path,
        cases=dev_cases,
        grader_path=grader_path,
        runner_cmd=eff_runner,
        grader_cmd=eff_grader,
        runs_per_case=runs_per_case,
    )
    incumbent_dev = baseline_dev
    baseline_tokens = max(1, baseline_dev["gross_tokens"])

    _append_eval_log(
        log_path,
        {
            "iter": 0,
            "ts": _now_iso(),
            "sha": baseline_sha[:7],
            "target": target_rel,
            "hypothesis": "baseline",
            "bytes_delta": 0,
            "dev_pass_rate": f"{baseline_dev['pass_rate']:.3f}",
            "blind_verdict": "-",
            "wall_s": baseline_dev["wall_s"],
            "gross_tokens": baseline_dev["gross_tokens"],
            "decision": "BASELINE",
            "reason": f"{baseline_dev['passed_checks']}/{baseline_dev['total_checks']} checks",
        },
    )

    baseline_holdout: dict[str, Any] | None = None
    if holdout_cases:
        baseline_holdout = _evaluate_personal_suite(
            skill_path=skill_path,
            cases=holdout_cases,
            grader_path=grader_path,
            runner_cmd=eff_runner,
            grader_cmd=eff_grader,
            runs_per_case=runs_per_case,
        )

    kept_iters = 0
    reverted_iters = 0
    consecutive_reverts = 0
    iterations_run = 0
    stop_reason = "max_iters"

    for it in range(1, max_iters + 1):
        if incumbent_dev["pass_rate"] >= target_pass_rate:
            stop_reason = "target_pass_rate"
            break
        iterations_run = it
        current_content = read_existing_text_nofollow(skill_path)
        if current_content is None:
            raise FileNotFoundError(f"target skill file not found: {skill_path}")

        try:
            hypothesis, new_content = _run_proposer_step(
                it=it,
                repo_root=repo_root,
                target_rel=target_rel,
                skill_path=skill_path,
                incumbent_dev=incumbent_dev,
                eff_proposer=eff_proposer,
            )
            check_single_file_lock(
                repo_root, target_rel, target_prefix=prefix_norm, allowed_extra=allowed_extra
            )
            if _hash_eval_dir(eval_dir) != eval_dir_hash:
                raise RuntimeError(
                    "Single-file edit lock violated: eval_dir contents changed during proposal."
                )
            if new_content == current_content:
                cand_bytes = incumbent_bytes
                bytes_delta = 0
                cand_dev: dict[str, Any] = {
                    "pass_rate": incumbent_dev["pass_rate"],
                    "wall_s": 0.0,
                    "gross_tokens": 0,
                }
                decision = "REVERT"
                reason = "no-op proposal (content unchanged)"
            else:
                atomic_write_text(skill_path, new_content, mode=None)
                check_single_file_lock(
                    repo_root, target_rel, target_prefix=prefix_norm, allowed_extra=allowed_extra
                )

                cand_bytes = skill_path.stat().st_size
                bytes_delta = cand_bytes - incumbent_bytes
                total_bytes_delta = cand_bytes - baseline_bytes

                cand_dev = _evaluate_personal_suite(
                    skill_path=skill_path,
                    cases=dev_cases,
                    grader_path=grader_path,
                    runner_cmd=eff_runner,
                    grader_cmd=eff_grader,
                    runs_per_case=runs_per_case,
                )
                check_single_file_lock(
                    repo_root, target_rel, target_prefix=prefix_norm, allowed_extra=allowed_extra
                )
                if _hash_eval_dir(eval_dir) != eval_dir_hash:
                    raise RuntimeError(
                        "Single-file edit lock violated: eval_dir contents changed during evaluation."
                    )

                regressions = _count_check_regressions(
                    incumbent_dev["check_py_passes"], cand_dev["check_py_passes"]
                )
                cost_ratio = cand_dev["gross_tokens"] / baseline_tokens if cand_dev["gross_tokens"] > 0 else 1.0

                decision, reason = evaluate_gate(
                    incumbent_rate=incumbent_dev["pass_rate"],
                    candidate_rate=cand_dev["pass_rate"],
                    regressions=regressions,
                    bytes_delta=bytes_delta,
                    total_bytes_delta=total_bytes_delta,
                    max_step_bytes=max_step_bytes,
                    max_total_bytes=max_total_bytes,
                    cost_ratio=cost_ratio,
                    max_cost_ratio=max_cost_ratio,
                )
        except BaseException:
            _revert_repo_safely(
                repo_root, incumbent_sha, preserve_untracked=allowed_extra, preserve_log_path=log_path
            )
            raise

        if decision.startswith("KEEP"):
            _git(repo_root, "add", "--", target_rel)
            has_staged = _git(repo_root, "diff", "--cached", "--quiet", check=False).returncode != 0
            if has_staged:
                _git(repo_root, "commit", "-m", f"evolve({target_rel}): iter {it} {decision} - {hypothesis[:60]}")
                incumbent_sha = _git_head(repo_root)
                incumbent_bytes = cand_bytes
                incumbent_dev = cand_dev
                kept_iters += 1
                consecutive_reverts = 0
            else:
                if _changed_paths(repo_root) - allowed_extra:
                    _revert_repo_safely(
                        repo_root, incumbent_sha, preserve_untracked=allowed_extra, preserve_log_path=log_path
                    )
                decision = "REVERT"
                reason = "no-op proposal (content unchanged)"
                reverted_iters += 1
                consecutive_reverts += 1
        else:
            if _changed_paths(repo_root) - allowed_extra:
                _revert_repo_safely(
                    repo_root, incumbent_sha, preserve_untracked=allowed_extra, preserve_log_path=log_path
                )
            reverted_iters += 1
            consecutive_reverts += 1

        _append_eval_log(
            log_path,
            {
                "iter": it,
                "ts": _now_iso(),
                "sha": incumbent_sha[:7],
                "target": target_rel,
                "hypothesis": hypothesis,
                "bytes_delta": bytes_delta,
                "dev_pass_rate": f"{cand_dev['pass_rate']:.3f}",
                "blind_verdict": "-",
                "wall_s": cand_dev["wall_s"],
                "gross_tokens": cand_dev["gross_tokens"],
                "decision": decision,
                "reason": reason,
            },
        )
        if consecutive_reverts >= max_consecutive_reverts:
            stop_reason = "max_consecutive_reverts"
            break

    overfit_warning = False
    final_holdout: dict[str, Any] | None = None
    if holdout_cases and baseline_holdout is not None:
        final_holdout = _evaluate_personal_suite(
            skill_path=skill_path,
            cases=holdout_cases,
            grader_path=grader_path,
            runner_cmd=eff_runner,
            grader_cmd=eff_grader,
            runs_per_case=runs_per_case,
        )
        b_rate = baseline_holdout["pass_rate"]
        f_rate = final_holdout["pass_rate"]
        overfit_warning = f_rate < b_rate - 1e-9
        h_dec = "OVERFIT_WARNING" if overfit_warning else "HOLDOUT_PASS"
        _append_eval_log(
            log_path,
            {
                "iter": "holdout",
                "ts": _now_iso(),
                "sha": incumbent_sha[:7],
                "target": target_rel,
                "hypothesis": "locked holdout generalization check",
                "bytes_delta": incumbent_bytes - baseline_bytes,
                "dev_pass_rate": f"{f_rate:.3f}",
                "blind_verdict": "-",
                "wall_s": final_holdout["wall_s"],
                "gross_tokens": final_holdout["gross_tokens"],
                "decision": h_dec,
                "reason": f"holdout {b_rate:.3f} -> {f_rate:.3f}",
            },
        )

    return {
        "baseline_sha": baseline_sha,
        "final_sha": incumbent_sha,
        "iterations_run": iterations_run,
        "kept_iters": kept_iters,
        "reverted_iters": reverted_iters,
        "stop_reason": stop_reason,
        "baseline_dev_rate": baseline_dev["pass_rate"],
        "final_dev_rate": incumbent_dev["pass_rate"],
        "net_bytes_delta": incumbent_bytes - baseline_bytes,
        "overfit_warning": overfit_warning,
        "baseline_holdout_rate": baseline_holdout["pass_rate"] if baseline_holdout else None,
        "final_holdout_rate": final_holdout["pass_rate"] if final_holdout else None,
        "eval_log": str(log_path),
        "grader": grader_info,
    }


def _load_scorecard_metrics(run_dirs: Sequence[Path]) -> dict[str, Any]:
    hold_pass = 0
    hold_total = 0
    repo_pass = 0
    repo_total = 0
    wall_s = 0.0
    gross_tokens = 0
    by_task: dict[str, dict[str, Any]] = {}

    for raw_rdir in run_dirs:
        if raw_rdir.is_symlink():
            raise ValueError(f"refusing symlinked run_dir: {raw_rdir}")
        rdir = raw_rdir.resolve()
        sc_text = read_existing_text_nofollow(rdir / "scorecard.json")
        if sc_text is None:
            raise FileNotFoundError(f"missing scorecard.json in {rdir}")
        sc = json.loads(sc_text)
        if not isinstance(sc, dict):
            raise ValueError(f"invalid scorecard.json object in {rdir}")

        prov = sc.get("provenance") if isinstance(sc.get("provenance"), dict) else {}
        tid = str(prov.get("task_id") or rdir.name)
        checks = sc.get("checks") if isinstance(sc.get("checks"), dict) else {}
        ht_obj = checks.get("holdout_tests") if isinstance(checks.get("holdout_tests"), dict) else {}
        rt_obj = checks.get("repo_tests_hermetic") if isinstance(checks.get("repo_tests_hermetic"), dict) else {}

        hp = _safe_int(ht_obj.get("passed_count"))
        ht = _safe_int(ht_obj.get("total_count"))
        rp = _safe_int(rt_obj.get("passed_count"))
        rt = _safe_int(rt_obj.get("total_count"))
        repo_passed = bool(rt_obj.get("passed")) if "passed" in rt_obj else (rt > 0 and rp == rt)
        repo_failed = max(0, rt - rp) if rt_obj.get("total_count") is not None else (0 if repo_passed else 1)

        cost = sc.get("cost") if isinstance(sc.get("cost"), dict) else {}
        toks = cost.get("tokens_total") if isinstance(cost.get("tokens_total"), dict) else {}
        gt = (
            _safe_int(toks.get("input_tokens"))
            + _safe_int(toks.get("cache_read_tokens"))
            + _safe_int(toks.get("output_tokens"))
        )
        if gt == 0 and "total_tokens" in toks:
            gt = _safe_int(toks.get("total_tokens"))
        ws = _safe_float(cost.get("wall_clock_seconds"))
        am = prov.get("arm_manifest") if isinstance(prov.get("arm_manifest"), dict) else {}
        git_sha = str(am.get("git_sha") or "")

        hold_pass += hp
        hold_total += ht
        repo_pass += rp
        repo_total += rt
        wall_s += ws
        gross_tokens += gt
        by_task[tid] = {
            "hold_pass": hp,
            "hold_total": ht,
            "repo_pass": rp,
            "repo_total": rt,
            "repo_passed": repo_passed,
            "repo_failed": repo_failed,
            "gross_tokens": gt,
            "wall_s": ws,
            "git_sha": git_sha,
        }

    hold_rate = (
        round(hold_pass / hold_total, 4)
        if hold_total
        else (round(repo_pass / repo_total, 4) if repo_total else 0.0)
    )
    return {
        "hold_pass": hold_pass,
        "hold_total": hold_total,
        "hold_rate": hold_rate,
        "repo_pass": repo_pass,
        "repo_total": repo_total,
        "wall_s": round(wall_s, 1),
        "gross_tokens": gross_tokens,
        "by_task": by_task,
    }


def _read_state(state_dir: Path) -> tuple[Path, Path, dict[str, Any]]:
    sdir = _resolve_state_dir(state_dir, create=False)
    state_path = sdir / "state.json"
    raw = read_existing_text_nofollow(state_path)
    if raw is None:
        raise FileNotFoundError(f"missing state.json in {sdir}")
    state = json.loads(raw)
    if not isinstance(state, dict):
        raise ValueError(f"invalid state.json in {sdir}")
    return sdir, state_path, state


def _run_restore_hook(
    restore_cmd: Sequence[str] | str | None,
    *,
    repo_root: Path,
    state_dir: Path,
    state: Mapping[str, Any],
    check: bool,
) -> None:
    if restore_cmd is None:
        return
    if isinstance(restore_cmd, str) and not restore_cmd.strip():
        return
    parsed = _parse_cmd(restore_cmd)
    inc_sha = str(state.get("incumbent_sha") or "")
    target_rel = str(state.get("target_file") or "")
    cmd = [
        inc_sha if tok == "{incumbent_sha}" else (str(repo_root) if tok == "{repo}" else tok)
        for tok in parsed
    ]
    env = dict(os.environ)
    env.update(
        {
            "EVOLVE_REPO_ROOT": str(repo_root),
            "EVOLVE_STATE_DIR": str(state_dir),
            "EVOLVE_INCUMBENT_SHA": inc_sha,
            "EVOLVE_TARGET_FILE": target_rel,
        }
    )
    subprocess.run(cmd, cwd=str(repo_root), env=env, check=check)


def init_evolve_state(
    *,
    mode: str,
    repo: Path,
    target_file: str,
    state_dir: Path,
    target_prefix: str = "",
    max_step_bytes: int = 1024,
    max_total_bytes: int = 4096,
    max_cost_ratio: float = 1.25,
    max_consecutive_reverts: int = 3,
    dev_tasks: Sequence[str] = (),
    holdout_tasks: Sequence[str] = (),
    eval_dir: Path | None = None,
    allow_protected_branch: bool = False,
) -> dict[str, Any]:
    """Initialize generalized Mode A/B evolution state on a git repository."""
    norm_mode = str(mode or "").strip().lower()
    if norm_mode not in ("personal", "benchmark"):
        raise ValueError(f"invalid mode {mode!r}; expected 'personal' or 'benchmark'")

    repo_root = _resolve_repo_root(repo)
    branch = _git_branch(repo_root)
    if norm_mode == "benchmark" and not allow_protected_branch and _is_protected_branch(branch):
        raise ValueError(
            f"refusing benchmark evolution on protected branch {branch!r}; use a scratch branch."
        )

    target_rel = _normalize_rel(target_file)
    prefix_norm = _normalize_prefix(target_prefix)
    if prefix_norm and not _matches_prefix(target_rel, prefix_norm):
        raise ValueError(
            f"Mode {norm_mode} target {target_rel!r} must live under target_prefix {prefix_norm!r}"
        )

    target_path = _reject_rel_symlinks(repo_root, target_rel)
    if not target_path.is_file():
        raise FileNotFoundError(f"target file not found: {target_path}")

    sdir = _resolve_state_dir(state_dir, create=True)
    eval_abs = Path(os.path.abspath(os.path.expanduser(eval_dir))) if eval_dir is not None else None
    allowed_extra = _allowed_repo_extras(repo_root, state_dir=sdir, eval_dir=eval_abs)
    check_single_file_lock(repo_root, target_rel, target_prefix=prefix_norm, allowed_extra=allowed_extra)
    dirty = _changed_paths(repo_root) - allowed_extra
    if dirty:
        raise ValueError(f"working tree must be clean before evolve init (dirty: {sorted(dirty)})")

    baseline_sha = _git_head(repo_root)
    baseline_bytes = target_path.stat().st_size
    log_path = (eval_abs / "eval_log.tsv") if eval_abs is not None else (sdir / "eval_log.tsv")
    if read_existing_text_nofollow(log_path) is None:
        atomic_write_text(log_path, EVAL_LOG_HEADER, mode=0o600)

    state: dict[str, Any] = {
        "schema_version": 2,
        "mode": norm_mode,
        "repo": str(repo_root),
        "branch": branch,
        "target_file": target_rel,
        "target_prefix": prefix_norm,
        "dev_tasks": list(dev_tasks),
        "holdout_tasks": list(holdout_tasks),
        "eval_dir": str(eval_abs) if eval_abs is not None else None,
        "baseline_sha": baseline_sha,
        "baseline_bytes": baseline_bytes,
        "incumbent_sha": baseline_sha,
        "incumbent_bytes": baseline_bytes,
        "pending_candidate": None,
        "iter": 0,
        "kept_iters": 0,
        "reverted_iters": 0,
        "consecutive_reverts": 0,
        "max_step_bytes": int(max_step_bytes),
        "max_total_bytes": int(max_total_bytes),
        "max_cost_ratio": float(max_cost_ratio),
        "max_consecutive_reverts": int(max_consecutive_reverts),
        "eval_log": str(log_path),
    }
    atomic_write_text(sdir / "state.json", json.dumps(state, indent=2, sort_keys=True) + "\n", mode=0o600)
    return state


def commit_candidate(
    *,
    repo: Path,
    state_dir: Path,
    hypothesis: str,
) -> dict[str, Any]:
    """Enforce target_prefix + single-file lock and byte budget, then commit candidate."""
    repo_root = _resolve_repo_root(repo)
    sdir, state_path, state = _read_state(state_dir)
    if state.get("pending_candidate") is not None:
        raise ValueError(
            "a candidate commit is already pending; run `decide` before committing another candidate."
        )
    cur_branch = _git_branch(repo_root)
    if cur_branch != state["branch"]:
        raise ValueError(f"branch mismatch: expected {state['branch']!r}, got {cur_branch!r}")

    target_rel = _normalize_rel(str(state["target_file"]))
    prefix_norm = _normalize_prefix(str(state.get("target_prefix") or ""))
    eval_abs = Path(state["eval_dir"]) if state.get("eval_dir") else None
    allowed_extra = _allowed_repo_extras(repo_root, state_dir=sdir, eval_dir=eval_abs)

    check_single_file_lock(repo_root, target_rel, target_prefix=prefix_norm, allowed_extra=allowed_extra)
    if target_rel not in _changed_paths(repo_root):
        raise ValueError(f"no edits detected in {target_rel!r}")

    target_path = _reject_rel_symlinks(repo_root, target_rel)
    if not target_path.is_file():
        raise FileNotFoundError(f"target file missing: {target_path}")

    cand_bytes = target_path.stat().st_size
    bytes_delta = cand_bytes - int(state["incumbent_bytes"])
    total_bytes_delta = cand_bytes - int(state["baseline_bytes"])
    if bytes_delta > int(state["max_step_bytes"]):
        raise ValueError(f"step byte delta {bytes_delta:+d} B exceeds +{state['max_step_bytes']} B")
    if total_bytes_delta > int(state["max_total_bytes"]):
        raise ValueError(f"total byte delta {total_bytes_delta:+d} B exceeds +{state['max_total_bytes']} B")

    clean_hyp = redact_secrets(" ".join(str(hypothesis or "").split()))
    if not clean_hyp:
        raise ValueError("hypothesis must be non-empty")

    next_iter = int(state["iter"]) + 1
    _git(repo_root, "add", "--", target_rel)
    _git(repo_root, "commit", "-m", f"evolve({target_rel}): iter {next_iter} candidate - {clean_hyp[:60]}")
    cand_sha = _git_head(repo_root)

    pending = {
        "iter": next_iter,
        "candidate_sha": cand_sha,
        "hypothesis": clean_hyp,
        "candidate_bytes": cand_bytes,
        "bytes_delta": bytes_delta,
        "total_bytes_delta": total_bytes_delta,
    }
    state["iter"] = next_iter
    state["pending_candidate"] = pending
    atomic_write_text(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n", mode=0o600)
    return pending


def _score_blind_pairs(
    pair_dirs: Sequence[Path],
    cand_set: set[str],
    expected_dev_tasks: set[str],
) -> tuple[list[Path], list[str], set[str]]:
    inc_runs: list[Path] = []
    blind_outcomes: list[str] = []
    seen_pair_tasks: set[str] = set()

    for raw_pdir in pair_dirs:
        if raw_pdir.is_symlink():
            raise ValueError(f"refusing symlinked pair_dir: {raw_pdir}")
        pdir = raw_pdir.resolve()
        verdict_text = read_existing_text_nofollow(pdir / "judge_verdict.md")
        if verdict_text is None or not verdict_text.strip():
            raise FileNotFoundError(f"missing or empty judge_verdict.md in {pdir}")
        reveal_text = read_existing_text_nofollow(pdir / "reveal_key.json")
        if reveal_text is None:
            raise FileNotFoundError(f"missing reveal_key.json in {pdir}")

        winner_slot = _parse_verdict_winner(verdict_text)
        if winner_slot not in ("X", "Y", "Tie"):
            raise ValueError(f"cannot parse Overall winner (X|Y|Tie) from {pdir / 'judge_verdict.md'}")
        reveal = json.loads(reveal_text)
        if not isinstance(reveal, dict):
            raise ValueError(f"invalid reveal_key.json in {pdir}")
        task_id = str(reveal.get("task_id") or "")
        if not task_id:
            raise ValueError(f"missing task_id in reveal_key.json: {pdir}")
        if task_id in seen_pair_tasks:
            raise ValueError(f"duplicate blind pair for task {task_id!r}")
        if expected_dev_tasks and task_id not in expected_dev_tasks:
            raise ValueError(
                f"pair {pdir} task {task_id!r} is not in configured dev_tasks {sorted(expected_dev_tasks)}"
            )
        seen_pair_tasks.add(task_id)

        cand_slots: list[tuple[str, Path]] = []
        inc_slots: list[tuple[str, Path]] = []
        for slot in ("X", "Y"):
            slot_obj = reveal.get(slot)
            if not isinstance(slot_obj, dict) or not slot_obj.get("run_dir"):
                raise ValueError(f"pair {pdir} missing run_dir for slot {slot}")
            raw_rdir = Path(str(slot_obj["run_dir"]))
            if raw_rdir.is_symlink():
                raise ValueError(f"refusing symlinked run_dir in reveal_key: {raw_rdir}")
            rdir = raw_rdir.resolve()
            if str(rdir) in cand_set:
                cand_slots.append((slot, rdir))
            else:
                inc_slots.append((slot, rdir))
        if len(cand_slots) != 1 or len(inc_slots) != 1:
            raise ValueError(f"pair {pdir} must match exactly 1 candidate run and 1 incumbent run")
        cand_slot = cand_slots[0][0]
        inc_runs.append(inc_slots[0][1])

        if winner_slot == cand_slot:
            blind_outcomes.append("Winner")
        elif winner_slot == "Tie":
            blind_outcomes.append("Tie")
        else:
            blind_outcomes.append("Loss")

    if expected_dev_tasks and seen_pair_tasks != expected_dev_tasks:
        raise ValueError(
            f"pair_dirs tasks {sorted(seen_pair_tasks)} do not cover dev_tasks {sorted(expected_dev_tasks)} 1-to-1"
        )
    return inc_runs, blind_outcomes, seen_pair_tasks


def decide_iteration(
    *,
    repo: Path,
    state_dir: Path,
    candidate_runs: Sequence[Path],
    pair_dirs: Sequence[Path],
    restore_cmd: Sequence[str] | str | None = None,
) -> dict[str, Any]:
    """Evaluate candidate dev runs + blind pair verdicts, KEEP or REVERT via git reset --hard."""
    repo_root = _resolve_repo_root(repo)
    sdir, state_path, state = _read_state(state_dir)
    pending = state.get("pending_candidate")
    if not isinstance(pending, dict) or not pending:
        raise ValueError("no pending candidate to decide; run commit-candidate first")
    if not candidate_runs or not pair_dirs:
        raise ValueError("candidate_runs and pair_dirs must both be non-empty")

    expected_dev_tasks = set(state.get("dev_tasks") or [])
    cand_resolved: list[Path] = []
    for p in candidate_runs:
        if p.is_symlink():
            raise ValueError(f"refusing symlinked candidate_run: {p}")
        cand_resolved.append(p.resolve())
    cand_set = {str(p) for p in cand_resolved}
    if len(cand_set) != len(cand_resolved):
        raise ValueError("duplicate candidate_run path passed to decide")

    inc_runs, blind_outcomes, seen_pair_tasks = _score_blind_pairs(
        pair_dirs, cand_set, expected_dev_tasks
    )

    inc_metrics = _load_scorecard_metrics(inc_runs)
    cand_metrics = _load_scorecard_metrics(cand_resolved)
    if expected_dev_tasks and set(cand_metrics["by_task"].keys()) != expected_dev_tasks:
        raise ValueError(
            f"candidate_runs tasks {sorted(cand_metrics['by_task'].keys())} do not match dev_tasks {sorted(expected_dev_tasks)}"
        )
    if set(cand_metrics["by_task"].keys()) != seen_pair_tasks:
        raise ValueError(
            f"candidate_runs tasks {sorted(cand_metrics['by_task'].keys())} do not match pair_dirs tasks {sorted(seen_pair_tasks)}"
        )

    regressions = 0
    for tid, im in inc_metrics["by_task"].items():
        cm = cand_metrics["by_task"].get(tid)
        if not cm:
            regressions += 1
            continue
        if cm["hold_pass"] < im["hold_pass"]:
            regressions += 1
        elif im["repo_passed"] and not cm["repo_passed"]:
            regressions += 1
        elif im["repo_failed"] == 0 and cm["repo_failed"] > 0:
            regressions += 1

    cost_ratio = (
        cand_metrics["gross_tokens"] / max(1, inc_metrics["gross_tokens"])
        if cand_metrics["gross_tokens"] > 0
        else 1.0
    )

    decision, reason = evaluate_gate(
        incumbent_rate=inc_metrics["hold_rate"],
        candidate_rate=cand_metrics["hold_rate"],
        regressions=regressions,
        bytes_delta=int(pending["bytes_delta"]),
        total_bytes_delta=int(pending["total_bytes_delta"]),
        max_step_bytes=int(state["max_step_bytes"]),
        max_total_bytes=int(state["max_total_bytes"]),
        cost_ratio=cost_ratio,
        max_cost_ratio=float(state["max_cost_ratio"]),
        blind_outcomes=blind_outcomes,
    )

    eval_abs = Path(state["eval_dir"]) if state.get("eval_dir") else None
    allowed_extra = _allowed_repo_extras(repo_root, state_dir=sdir, eval_dir=eval_abs)
    log_path = Path(str(state["eval_log"]))

    if decision.startswith("KEEP"):
        state["incumbent_sha"] = pending["candidate_sha"]
        state["incumbent_bytes"] = pending["candidate_bytes"]
        state["kept_iters"] = int(state["kept_iters"]) + 1
        state["consecutive_reverts"] = 0
    else:
        _revert_repo_safely(
            repo_root,
            str(state["incumbent_sha"]),
            preserve_untracked=allowed_extra,
            preserve_log_path=log_path,
        )
        state["reverted_iters"] = int(state["reverted_iters"]) + 1
        state["consecutive_reverts"] = int(state["consecutive_reverts"]) + 1
        _run_restore_hook(restore_cmd, repo_root=repo_root, state_dir=sdir, state=state, check=True)

    _append_eval_log(
        log_path,
        {
            "iter": pending["iter"],
            "ts": _now_iso(),
            "sha": str(state["incumbent_sha"])[:7],
            "target": state["target_file"],
            "hypothesis": pending["hypothesis"],
            "bytes_delta": pending["bytes_delta"],
            "dev_pass_rate": f"{cand_metrics['hold_rate']:.3f}",
            "blind_verdict": ",".join(blind_outcomes),
            "wall_s": cand_metrics["wall_s"],
            "gross_tokens": cand_metrics["gross_tokens"],
            "decision": decision,
            "reason": reason,
        },
    )
    state["pending_candidate"] = None
    atomic_write_text(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n", mode=0o600)
    return {
        "decision": decision,
        "reason": reason,
        "incumbent_sha": state["incumbent_sha"],
        "incumbent_bytes": state["incumbent_bytes"],
        "bytes_delta": int(pending["bytes_delta"]),
        "cost_ratio": round(cost_ratio, 4),
        "blind_outcomes": blind_outcomes,
        "stop_recommended": state["consecutive_reverts"] >= int(state["max_consecutive_reverts"]),
    }


def finalize_evolve(
    *,
    repo: Path,
    state_dir: Path,
    baseline_holdouts: Sequence[Path],
    final_holdouts: Sequence[Path],
    restore_cmd: Sequence[str] | str | None = None,
) -> dict[str, Any]:
    """Compare locked holdout runs once at the end of Mode B evolution."""
    repo_root = _resolve_repo_root(repo)
    sdir, _, state = _read_state(state_dir)
    expected_holdouts = set(state.get("holdout_tasks") or [])
    if not baseline_holdouts or not final_holdouts:
        raise ValueError("baseline_holdouts and final_holdouts must both be non-empty")

    try:
        base_m = _load_scorecard_metrics(baseline_holdouts)
        fin_m = _load_scorecard_metrics(final_holdouts)
        if expected_holdouts:
            if set(base_m["by_task"].keys()) != expected_holdouts or set(fin_m["by_task"].keys()) != expected_holdouts:
                raise ValueError(
                    f"holdout runs must cover holdout_tasks {sorted(expected_holdouts)} 1-to-1"
                )
        elif set(base_m["by_task"].keys()) != set(fin_m["by_task"].keys()):
            raise ValueError(
                f"baseline holdouts {sorted(base_m['by_task'].keys())} do not match final holdouts {sorted(fin_m['by_task'].keys())}"
            )

        overfit_warning = fin_m["hold_rate"] < base_m["hold_rate"] - 1e-9
        dec = "OVERFIT_WARNING" if overfit_warning else "HOLDOUT_PASS"
        _append_eval_log(
            Path(str(state["eval_log"])),
            {
                "iter": "holdout",
                "ts": _now_iso(),
                "sha": str(state["incumbent_sha"])[:7],
                "target": state["target_file"],
                "hypothesis": "locked holdout generalization check",
                "bytes_delta": int(state["incumbent_bytes"]) - int(state["baseline_bytes"]),
                "dev_pass_rate": f"{fin_m['hold_rate']:.3f}",
                "blind_verdict": "-",
                "wall_s": fin_m["wall_s"],
                "gross_tokens": fin_m["gross_tokens"],
                "decision": dec,
                "reason": f"holdout {base_m['hold_rate']:.3f} -> {fin_m['hold_rate']:.3f}",
            },
        )
        return {
            "baseline_holdout_rate": base_m["hold_rate"],
            "final_holdout_rate": fin_m["hold_rate"],
            "overfit_warning": overfit_warning,
            "decision": dec,
            "incumbent_sha": state["incumbent_sha"],
            "eval_log": state["eval_log"],
        }
    finally:
        _run_restore_hook(restore_cmd, repo_root=repo_root, state_dir=sdir, state=state, check=False)


def _find_cli_bin(name: str) -> str:
    hit = _locate_cli_bin(name, os.environ, resolve_home())
    if hit is None:
        raise FileNotFoundError(f"required CLI binary not found on PATH: {name}")
    return hit


def _extract_json_object(raw_text: str) -> str:
    raw = raw_text.strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise RuntimeError(f"no JSON object found in CLI output: {raw[:200]}")
    return raw[start : end + 1]


def _run_vendor_prompt(vendor: str, prompt: str, *, json_output: bool = False) -> tuple[str, int, float]:
    cli = _find_cli_bin(vendor)
    if prompt.startswith("-"):
        prompt = f"Instructions:\n{prompt}"
    env = dict(os.environ)
    t0 = time.monotonic()
    if vendor == "codex":
        if not env.get("CODEX_HOME", "").strip():
            codex_dir, _ = resolve_codex_home(env=env, require_auth=False)
            if codex_dir is not None:
                env["CODEX_HOME"] = str(codex_dir)
        with tempfile.TemporaryDirectory(prefix="evolve-codex-") as td:
            last_msg = Path(td) / "last.txt"
            cmd = [cli, "exec", "--skip-git-repo-check", "-s", "read-only", "-o", str(last_msg)]
            if json_output:
                cmd.append("--json")
            cmd.append(prompt)
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
            elapsed = round(time.monotonic() - t0, 3)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout).strip())
            tokens = 0
            if json_output:
                for line in proc.stdout.splitlines():
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(ev, dict) and isinstance(ev.get("usage"), dict):
                        u = ev["usage"]
                        tokens += _safe_int(u.get("input_tokens")) + _safe_int(u.get("output_tokens"))
            text = last_msg.read_text(encoding="utf-8") if last_msg.is_file() else proc.stdout
            return text, tokens, elapsed

    cmd = [cli]
    if json_output:
        cmd.extend(["--output-format", "json"])
    cmd.extend(["-p", prompt])
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    elapsed = round(time.monotonic() - t0, 3)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip())
    tokens = 0
    text = proc.stdout
    if json_output:
        try:
            obj = json.loads(proc.stdout)
            if isinstance(obj, dict):
                text = str(obj.get("response") or obj.get("text") or obj.get("output") or proc.stdout)
                usage = obj.get("usage") or {}
                if isinstance(usage, dict):
                    tokens = _safe_int(usage.get("total_tokens")) or (
                        _safe_int(usage.get("input_tokens")) + _safe_int(usage.get("output_tokens"))
                    )
        except json.JSONDecodeError:
            pass
    return text, tokens, elapsed


def _default_personal_runner(vendor: str) -> int:
    skill = Path(os.environ["EVOLVE_SKILL_PATH"]).read_text(encoding="utf-8")
    case_in = Path(os.environ["EVOLVE_INPUT_PATH"]).read_text(encoding="utf-8")
    out_path = Path(os.environ["EVOLVE_OUTPUT_PATH"])
    prompt = f"Follow these skill instructions strictly:\n\n{skill}\n\n---\n\nTask:\n{case_in}\n"
    text, tokens, elapsed = _run_vendor_prompt(vendor, prompt, json_output=True)
    out_path.write_text(text, encoding="utf-8")
    print(json.dumps({"wall_s": elapsed, "gross_tokens": tokens}))
    return 0


def _default_personal_grader(vendor: str) -> int:
    grader_rubric = Path(os.environ["EVOLVE_GRADER_PATH"]).read_text(encoding="utf-8")
    case_in = Path(os.environ["EVOLVE_INPUT_PATH"]).read_text(encoding="utf-8")
    output = Path(os.environ["EVOLVE_OUTPUT_PATH"]).read_text(encoding="utf-8")
    exp_path = Path(os.environ["EVOLVE_CASE_DIR"]) / "expected.md"
    expected = exp_path.read_text(encoding="utf-8") if (exp_path.is_file() and not exp_path.is_symlink()) else ""
    prompt = (
        f"{grader_rubric}\n\n---\nInput:\n{case_in}\n\nExpected:\n{expected}\n\nCandidate Output:\n{output}\n\n"
        'Respond with ONLY valid JSON: {"checks": [{"id": "...", "pass": true|false, "reason": "..."}]}'
    )
    text, _, _ = _run_vendor_prompt(vendor, prompt, json_output=False)
    print(_extract_json_object(text))
    return 0


def _default_personal_proposer(vendor: str) -> int:
    skill = Path(os.environ["EVOLVE_SKILL_PATH"]).read_text(encoding="utf-8")
    feedback = Path(os.environ["EVOLVE_FEEDBACK_PATH"]).read_text(encoding="utf-8")
    prompt = (
        "Propose ONE targeted improvement (or bloat pruning) to this SKILL.md based ONLY on the dev failures below.\n"
        "Do NOT add fluff; prefer deleting or tightening wording.\n"
        f"Current SKILL.md:\n{skill}\n\nDev failures:\n{feedback}\n\n"
        'Respond with ONLY valid JSON: {"hypothesis": "one sentence", "content": "full updated SKILL.md"}'
    )
    text, _, _ = _run_vendor_prompt(vendor, prompt, json_output=False)
    print(_extract_json_object(text))
    return 0


def _internal_main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Internal Mode A vendor adapters.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("_default-runner", "_default-grader", "_default-proposer"):
        p = sub.add_parser(name)
        p.add_argument("--vendor", default="codex")
    args = parser.parse_args(argv)
    vendor = VENDOR_BIN_MAP.get(args.vendor.strip().lower(), args.vendor.strip().lower())
    try:
        if args.cmd == "_default-runner":
            return _default_personal_runner(vendor)
        if args.cmd == "_default-grader":
            return _default_personal_grader(vendor)
        return _default_personal_proposer(vendor)
    except (ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
        print(f"evolve_loop: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_internal_main())
