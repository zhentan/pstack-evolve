"""Deterministic scaffolding and linting for per-project elemental docs.

Supports `/design-principles`, `/project-goals`, and `/empirical-research` with
two storage scopes:
- `repo` (default): `<repo>/.agents/{design-principles.md,project-goals.md,research/}`
- `private`: `<memory-dir>/projects/<repo-slug>/{design-principles.md,project-goals.md,research/}`
  (safe for shared/coworker repositories where agent docs should stay off shared branches)
"""

from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .pointer import atomic_write_text, ensure_dir_nofollow, reject_symlink_chain

PRINCIPLES_FILENAME = "design-principles.md"
GOALS_FILENAME = "project-goals.md"
RESEARCH_DIRNAME = "research"

PRINCIPLES_TEMPLATE = "design-principles-template.md"
GOALS_TEMPLATE = "project-goals-template.md"
RESEARCH_TEMPLATE = "empirical-research-template.md"

VALID_SCOPES = frozenset({"auto", "repo", "private"})
VALID_KINDS = frozenset({"principles", "goals", "all"})
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_PRINCIPLE_ID_RE = re.compile(r"\bP\d+\b")
_TRADEOFF_RE = re.compile(r"(?i)\b(?:tradeoff|when\b.+\bchoose|prefer\b.+\bover|rather than)\b")
_METRIC_OR_VERIFY_RE = re.compile(r"(?i)(?:\b(?:verify|metric|target|command|predicate)\s*:|`[^`\n]{3,}`)")


def _default_templates_dir() -> Path:
    here = Path(__file__).resolve()
    candidates = [here.parents[1] / "templates"]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "schema" / "templates")
        candidates.append(here.parents[2] / "templates")
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0]


def _resolve_repo_root(repo_dir: Path) -> Path:
    raw = Path(os.path.abspath(os.path.expanduser(repo_dir)))
    if not raw.exists() or not raw.is_dir():
        raise FileNotFoundError(f"repository directory not found: {raw}")
    if raw.is_symlink():
        raise ValueError(f"refusing symlinked repo_dir: {raw}")
    proc = subprocess.run(
        ["git", "-C", str(raw), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(os.path.abspath(proc.stdout.strip()))
    return raw


def _sanitize_slug(raw: str, *, label: str) -> str:
    slug = raw.strip().lower()
    if not slug or "/" in slug or "\\" in slug or ".." in slug or not _SLUG_RE.match(slug):
        raise ValueError(f"invalid {label} {raw!r}: must match {_SLUG_RE.pattern}")
    return slug


def _repo_slug(repo_root: Path) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", repo_root.name).strip(".-").lower()
    if not cleaned:
        raise ValueError(f"cannot derive safe repo slug from {repo_root}")
    return cleaned[:64]


def _base_dir_for_scope(repo_root: Path, memory_dir: Path, scope: str) -> tuple[str, Path, int, int]:
    if scope not in VALID_SCOPES:
        raise ValueError(f"unsupported scope {scope!r}; expected one of {sorted(VALID_SCOPES)}")
    slug = _repo_slug(repo_root)
    repo_base = repo_root / ".agents"
    priv_base = Path(os.path.abspath(os.path.expanduser(memory_dir))) / "projects" / slug

    if scope == "auto":
        repo_has = (
            (repo_base / PRINCIPLES_FILENAME).exists()
            or (repo_base / GOALS_FILENAME).exists()
            or (repo_base / RESEARCH_DIRNAME).exists()
        )
        priv_has = (
            (priv_base / PRINCIPLES_FILENAME).exists()
            or (priv_base / GOALS_FILENAME).exists()
            or (priv_base / RESEARCH_DIRNAME).exists()
        )
        if repo_has or not priv_has:
            resolved_scope = "repo"
        else:
            resolved_scope = "private"
    else:
        resolved_scope = scope

    if resolved_scope == "private":
        return "private", priv_base, 0o700, 0o600
    return "repo", repo_base, 0o755, 0o644


def _count_lines_safe(path: Path) -> int:
    if not path.is_file() or path.is_symlink():
        return 0
    return len(path.read_text(encoding="utf-8").splitlines())


def locate_project_docs(
    *,
    repo_dir: Path,
    memory_dir: Path,
    scope: str = "auto",
) -> dict[str, Any]:
    """Locate per-project principles, goals, and empirical research paths."""
    repo_root = _resolve_repo_root(repo_dir)
    resolved_scope, base_dir, _, _ = _base_dir_for_scope(repo_root, memory_dir, scope)
    reject_symlink_chain(base_dir)
    p_path = base_dir / PRINCIPLES_FILENAME
    g_path = base_dir / GOALS_FILENAME
    r_dir = base_dir / RESEARCH_DIRNAME
    for candidate in (p_path, g_path, r_dir):
        if candidate.is_symlink():
            raise ValueError(f"refusing symlink at project doc path: {candidate}")

    return {
        "repo_root": str(repo_root),
        "repo_slug": _repo_slug(repo_root),
        "scope": resolved_scope,
        "base_dir": str(base_dir),
        "principles_path": str(p_path),
        "goals_path": str(g_path),
        "research_dir": str(r_dir),
        "principles_exists": p_path.is_file(),
        "goals_exists": g_path.is_file(),
        "principles_lines": _count_lines_safe(p_path),
        "goals_lines": _count_lines_safe(g_path),
    }


def init_project_docs(
    *,
    repo_dir: Path,
    memory_dir: Path,
    scope: str = "repo",
    kind: str = "all",
    templates_dir: Path | None = None,
) -> dict[str, Any]:
    """Idempotently scaffold per-project design-principles.md and/or project-goals.md."""
    if kind not in VALID_KINDS:
        raise ValueError(f"unsupported kind {kind!r}; expected one of {sorted(VALID_KINDS)}")
    repo_root = _resolve_repo_root(repo_dir)
    resolved_scope, base_dir, dir_mode, file_mode = _base_dir_for_scope(repo_root, memory_dir, scope)
    tpl_dir = (
        Path(os.path.abspath(os.path.expanduser(templates_dir)))
        if templates_dir is not None
        else _default_templates_dir()
    )
    if not tpl_dir.is_dir():
        raise FileNotFoundError(f"templates directory not found: {tpl_dir}")

    ensure_dir_nofollow(base_dir, mode=dir_mode)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    slug = _repo_slug(repo_root)

    targets: list[tuple[str, str]] = []
    if kind in ("principles", "all"):
        targets.append((PRINCIPLES_FILENAME, PRINCIPLES_TEMPLATE))
    if kind in ("goals", "all"):
        targets.append((GOALS_FILENAME, GOALS_TEMPLATE))

    created: list[str] = []
    for out_name, tpl_name in targets:
        dest = base_dir / out_name
        reject_symlink_chain(dest)
        if dest.exists():
            continue
        tpl_path = tpl_dir / tpl_name
        if not tpl_path.is_file():
            raise FileNotFoundError(f"template not found: {tpl_path}")
        rendered = (
            tpl_path.read_text(encoding="utf-8")
            .replace("{{PROJECT_NAME}}", slug)
            .replace("{{DATE}}", today)
        )
        atomic_write_text(dest, rendered, mode=file_mode)
        created.append(str(dest))

    info = locate_project_docs(repo_dir=repo_root, memory_dir=memory_dir, scope=resolved_scope)
    info["created"] = created
    return info


def check_project_docs(
    *,
    repo_dir: Path,
    memory_dir: Path,
    scope: str = "auto",
    max_lines: int = 80,
) -> dict[str, Any]:
    """Deterministically lint per-project principles and goals for bloat, placeholders, and falsifiability."""
    if max_lines < 10:
        raise ValueError("max_lines must be >= 10")
    info = locate_project_docs(repo_dir=repo_dir, memory_dir=memory_dir, scope=scope)
    p_path = Path(info["principles_path"])
    g_path = Path(info["goals_path"])
    issues: list[dict[str, str]] = []

    if not p_path.is_file() and not g_path.is_file():
        issues.append(
            {
                "file": info["base_dir"],
                "severity": "error",
                "message": f"Neither {PRINCIPLES_FILENAME} nor {GOALS_FILENAME} exists in {info['base_dir']}",
            }
        )

    if p_path.is_file():
        p_text = p_path.read_text(encoding="utf-8")
        p_lines = len(p_text.splitlines())
        if p_lines > max_lines:
            issues.append(
                {
                    "file": str(p_path),
                    "severity": "error",
                    "message": f"{PRINCIPLES_FILENAME} is {p_lines} lines (exceeds {max_lines}-line cap); prune or consolidate.",
                }
            )
        if "<!--" in p_text:
            issues.append(
                {
                    "file": str(p_path),
                    "severity": "error",
                    "message": f"{PRINCIPLES_FILENAME} still contains unfilled HTML comment placeholders.",
                }
            )
        if not _PRINCIPLE_ID_RE.search(p_text):
            issues.append(
                {
                    "file": str(p_path),
                    "severity": "error",
                    "message": f"{PRINCIPLES_FILENAME} has no numbered principles (P1, P2, ...).",
                }
            )
        if not _TRADEOFF_RE.search(p_text):
            issues.append(
                {
                    "file": str(p_path),
                    "severity": "error",
                    "message": f"{PRINCIPLES_FILENAME} lacks falsifiable tradeoff clauses (e.g. 'Tradeoff: When X vs Y, choose X').",
                }
            )

    if g_path.is_file():
        g_text = g_path.read_text(encoding="utf-8")
        g_lines = len(g_text.splitlines())
        if g_lines > max_lines:
            issues.append(
                {
                    "file": str(g_path),
                    "severity": "error",
                    "message": f"{GOALS_FILENAME} is {g_lines} lines (exceeds {max_lines}-line cap); prune or consolidate.",
                }
            )
        if "<!--" in g_text:
            issues.append(
                {
                    "file": str(g_path),
                    "severity": "error",
                    "message": f"{GOALS_FILENAME} still contains unfilled HTML comment placeholders.",
                }
            )
        if not _METRIC_OR_VERIFY_RE.search(g_text):
            issues.append(
                {
                    "file": str(g_path),
                    "severity": "error",
                    "message": f"{GOALS_FILENAME} has no measurable Metric/Verify predicates or verification commands.",
                }
            )

    return {
        **info,
        "max_lines": max_lines,
        "ok": len(issues) == 0,
        "issues": issues,
    }


def init_research_brief(
    *,
    repo_dir: Path,
    memory_dir: Path,
    slug: str,
    scope: str = "auto",
    title: str | None = None,
    templates_dir: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Scaffold an empirical research brief linked to the project's principles and goals."""
    clean_slug = _sanitize_slug(slug, label="slug")
    repo_root = _resolve_repo_root(repo_dir)
    resolved_scope, base_dir, dir_mode, file_mode = _base_dir_for_scope(repo_root, memory_dir, scope)
    tpl_dir = (
        Path(os.path.abspath(os.path.expanduser(templates_dir)))
        if templates_dir is not None
        else _default_templates_dir()
    )
    tpl_path = tpl_dir / RESEARCH_TEMPLATE
    if not tpl_path.is_file():
        raise FileNotFoundError(f"template not found: {tpl_path}")

    research_dir = base_dir / RESEARCH_DIRNAME
    ensure_dir_nofollow(base_dir, mode=dir_mode)
    ensure_dir_nofollow(research_dir, mode=dir_mode)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dest = research_dir / f"{today}-{clean_slug}.md"
    reject_symlink_chain(dest)
    if dest.exists() and not force:
        raise FileExistsError(f"research brief already exists (pass --force to overwrite): {dest}")

    heading = (title or clean_slug.replace("-", " ").title()).strip()
    rendered = (
        tpl_path.read_text(encoding="utf-8")
        .replace("{{PROJECT_NAME}}", _repo_slug(repo_root))
        .replace("{{TITLE}}", heading)
        .replace("{{DATE}}", today)
        .replace("{{PRINCIPLES_PATH}}", str(base_dir / PRINCIPLES_FILENAME))
        .replace("{{GOALS_PATH}}", str(base_dir / GOALS_FILENAME))
    )
    atomic_write_text(dest, rendered, mode=file_mode)

    return {
        "repo_root": str(repo_root),
        "repo_slug": _repo_slug(repo_root),
        "scope": resolved_scope,
        "brief_path": str(dest),
        "principles_path": str(base_dir / PRINCIPLES_FILENAME),
        "goals_path": str(base_dir / GOALS_FILENAME),
    }
