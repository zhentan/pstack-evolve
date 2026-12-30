"""Deterministic scaffolding and linting for per-project elemental docs.

Supports `/design-principles`, `/project-goals`, and `/empirical-research` with
two storage scopes:
- `repo` (default): `<repo>/.agents/{design-principles.md,project-goals.md,research/}`
- `private`: `<memory-dir>/projects/<repo-slug>-<hash8>/{design-principles.md,project-goals.md,research/}`
  (safe for shared/coworker repositories where agent docs should stay off shared branches;
   git worktrees resolve to the shared main worktree identity so private docs never drift)
"""

from __future__ import annotations

import hashlib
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
_PRINCIPLE_HEAD_RE = re.compile(r"^\s*(?:[-*+]\s+|#+\s+)(?:\*\*)?(P\d+)\b(.*)$")
_TRADEOFF_LINE_RE = re.compile(
    r"(?i)(?:\*\*trade-?off:\*\*|trade-?off\s*:)\s*(\S.+)$|\b(?:when\b.+\b(?:choose|prefer)|prefer\b.+\bover)\b"
)
_CHECK_LINE_RE = re.compile(r"(?i)(?:\*\*check:\*\*|check\s*:)\s*(\S.+)$")
_METRIC_LINE_RE = re.compile(r"(?i)(?:\*\*(?:metric|target|outcome):\*\*|(?:metric|target|outcome)\s*:)\s*(\S.+)$")
_VERIFY_LINE_RE = re.compile(r"(?i)(?:\*\*(?:verify|command|predicate):\*\*|(?:verify|command|predicate)\s*:)\s*(\S.+)$")
_TPL_TOKEN_RE = re.compile(r"\{\{(PROJECT_NAME|TITLE|DATE|PRINCIPLES_PATH|GOALS_PATH)\}\}")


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


def _render_template(template_text: str, mapping: dict[str, str]) -> str:
    """Single-pass placeholder substitution so user values containing {{TOKENS}} are never re-expanded."""
    return _TPL_TOKEN_RE.sub(lambda m: mapping.get(m.group(1), m.group(0)), template_text)


def _resolve_repo_identity(repo_dir: Path) -> tuple[Path, Path]:
    """Return (worktree_root, canonical_common_root).

    - `worktree_root` is the checkout root where repo-scope `.agents/` lives.
    - `canonical_common_root` resolves linked git worktrees back to the shared main
      repository root so private docs never split per worktree.
    """
    raw = Path(os.path.abspath(os.path.expanduser(repo_dir)))
    if not raw.exists() or not raw.is_dir():
        raise FileNotFoundError(f"repository directory not found: {raw}")
    resolved_dir = raw.resolve()

    try:
        top_proc = subprocess.run(
            ["git", "-C", str(resolved_dir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return resolved_dir, resolved_dir

    if top_proc.returncode != 0 or not top_proc.stdout.strip():
        return resolved_dir, resolved_dir

    worktree_root = Path(top_proc.stdout.strip()).resolve()
    try:
        common_proc = subprocess.run(
            ["git", "-C", str(worktree_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return worktree_root, worktree_root

    if common_proc.returncode == 0 and common_proc.stdout.strip():
        common_git = Path(common_proc.stdout.strip())
        if not common_git.is_absolute():
            common_git = (worktree_root / common_git).resolve()
        else:
            common_git = common_git.resolve()
        if common_git.name == ".git" and common_git.parent.is_dir():
            return worktree_root, common_git.parent.resolve()
    return worktree_root, worktree_root


def _sanitize_slug(raw: str, *, label: str) -> str:
    slug = raw.strip().lower()
    if not slug or "/" in slug or "\\" in slug or ".." in slug or not _SLUG_RE.match(slug):
        raise ValueError(f"invalid {label} {raw!r}: must match {_SLUG_RE.pattern}")
    return slug


def _repo_slug(canonical_root: Path) -> str:
    base = re.sub(r"[^a-zA-Z0-9._-]+", "-", canonical_root.name).strip(".-").lower()[:48]
    if not base:
        base = "repo"
    digest = hashlib.sha256(str(canonical_root).encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}"


def _reject_symlinks_under(anchor: Path, target: Path) -> None:
    """Reject symlinks along `target` relative to an already-resolved `anchor`."""
    try:
        rel = target.relative_to(anchor)
    except ValueError:
        reject_symlink_chain(target)
        return
    cur = anchor
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"refusing symlink in project doc path: {cur}")


def _anchor_docs_exist(base_dir: Path) -> bool:
    return (base_dir / PRINCIPLES_FILENAME).is_file() or (base_dir / GOALS_FILENAME).is_file()


def _base_dir_for_scope(
    worktree_root: Path,
    canonical_root: Path,
    memory_dir: Path,
    scope: str,
    *,
    require_anchor_for_auto: bool = False,
) -> tuple[str, Path, Path, int, int]:
    if scope not in VALID_SCOPES:
        raise ValueError(f"unsupported scope {scope!r}; expected one of {sorted(VALID_SCOPES)}")
    slug = _repo_slug(canonical_root)
    mem_abs = Path(os.path.abspath(os.path.expanduser(memory_dir)))
    repo_base = worktree_root / ".agents"
    priv_base = mem_abs / "projects" / slug

    # Check symlink safety only for scopes actually being probed/used
    if scope in ("auto", "repo"):
        _reject_symlinks_under(worktree_root, repo_base)
    if scope in ("auto", "private") and mem_abs.exists():
        _reject_symlinks_under(mem_abs, priv_base)

    if scope == "auto":
        repo_has = _anchor_docs_exist(repo_base)
        priv_has = _anchor_docs_exist(priv_base)
        if repo_has and priv_has:
            raise ValueError(
                f"project docs exist in both repo ({repo_base}) and private ({priv_base}) scopes; "
                "pass --scope repo or --scope private explicitly (or remove the duplicate)."
            )
        if repo_has:
            resolved_scope = "repo"
        elif priv_has:
            resolved_scope = "private"
        elif require_anchor_for_auto:
            raise ValueError(
                f"no {PRINCIPLES_FILENAME} or {GOALS_FILENAME} found for {slug}; "
                "pass --scope repo or --scope private explicitly so briefs are not written into a shared repo unexpectedly."
            )
        else:
            resolved_scope = "repo"
    else:
        resolved_scope = scope

    if resolved_scope == "private":
        return "private", priv_base, mem_abs, 0o700, 0o600
    return "repo", repo_base, worktree_root, 0o755, 0o644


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
    worktree_root, canonical_root = _resolve_repo_identity(repo_dir)
    resolved_scope, base_dir, anchor, _, _ = _base_dir_for_scope(
        worktree_root, canonical_root, memory_dir, scope
    )
    _reject_symlinks_under(anchor, base_dir)
    p_path = base_dir / PRINCIPLES_FILENAME
    g_path = base_dir / GOALS_FILENAME
    r_dir = base_dir / RESEARCH_DIRNAME
    for candidate in (p_path, g_path, r_dir):
        _reject_symlinks_under(anchor, candidate)

    return {
        "repo_root": str(worktree_root),
        "canonical_root": str(canonical_root),
        "repo_slug": _repo_slug(canonical_root),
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
    worktree_root, canonical_root = _resolve_repo_identity(repo_dir)
    resolved_scope, base_dir, anchor, dir_mode, file_mode = _base_dir_for_scope(
        worktree_root, canonical_root, memory_dir, scope
    )
    tpl_dir = (
        Path(os.path.abspath(os.path.expanduser(templates_dir)))
        if templates_dir is not None
        else _default_templates_dir()
    )
    if not tpl_dir.is_dir():
        raise FileNotFoundError(f"templates directory not found: {tpl_dir}")

    _reject_symlinks_under(anchor, base_dir)
    ensure_dir_nofollow(base_dir, mode=dir_mode)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    project_name = canonical_root.name or _repo_slug(canonical_root)

    targets: list[tuple[str, str]] = []
    if kind in ("principles", "all"):
        targets.append((PRINCIPLES_FILENAME, PRINCIPLES_TEMPLATE))
    if kind in ("goals", "all"):
        targets.append((GOALS_FILENAME, GOALS_TEMPLATE))

    created: list[str] = []
    for out_name, tpl_name in targets:
        dest = base_dir / out_name
        _reject_symlinks_under(anchor, dest)
        if dest.exists():
            continue
        tpl_path = tpl_dir / tpl_name
        if not tpl_path.is_file():
            raise FileNotFoundError(f"template not found: {tpl_path}")
        rendered = _render_template(
            tpl_path.read_text(encoding="utf-8"),
            {"PROJECT_NAME": project_name, "DATE": today},
        )
        atomic_write_text(dest, rendered, mode=file_mode)
        created.append(str(dest))

    info = locate_project_docs(repo_dir=worktree_root, memory_dir=memory_dir, scope=resolved_scope)
    info["created"] = created
    return info


def _parse_principle_blocks(text: str) -> list[tuple[str, list[str]]]:
    blocks: list[tuple[str, list[str]]] = []
    current_id: str | None = None
    current_lines: list[str] = []
    in_ignored_section = False
    for line in text.splitlines():
        if re.match(r"^##\s+", line):
            if current_id is not None:
                blocks.append((current_id, current_lines))
                current_id = None
                current_lines = []
            in_ignored_section = bool(re.match(r"(?i)^##\s+.*(?:evals?|logs?|history|invariants?)\b", line))
            continue
        if in_ignored_section:
            continue
        m = _PRINCIPLE_HEAD_RE.match(line)
        if m:
            if current_id is not None:
                blocks.append((current_id, current_lines))
            current_id = m.group(1)
            current_lines = [line]
        elif current_id is not None:
            current_lines.append(line)
    if current_id is not None:
        blocks.append((current_id, current_lines))
    return blocks


def _strip_empty_skeleton_markers(value: str) -> str:
    cleaned = re.sub(r"<!--.*?-->", "", value).strip()
    cleaned = cleaned.strip("`*_-: .\u2014\u2013").strip()
    return cleaned


def _section_has_nonempty_item(text: str, heading_regex: str) -> bool | None:
    """If a matching `##` section exists, return whether it contains at least one non-empty item; else None."""
    in_section = False
    found_section = False
    for line in text.splitlines():
        if re.match(r"^##\s+", line):
            if re.match(heading_regex, line, re.IGNORECASE):
                in_section = True
                found_section = True
            else:
                in_section = False
            continue
        if in_section:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or re.match(r"^[-*_]{3,}$", stripped):
                continue
            cleaned = re.sub(r"^\s*(?:[-*+]|\d+\.)\s*", "", line)
            if _strip_empty_skeleton_markers(cleaned):
                return True
    return False if found_section else None


def _has_real_match(pattern: re.Pattern[str], lines: list[str]) -> bool:
    for line in lines:
        m = pattern.search(line)
        if not m:
            continue
        # If capture group 1 matched, ensure the value after the label is genuinely non-empty
        if m.lastindex and m.group(1) is not None:
            if _strip_empty_skeleton_markers(m.group(1)):
                return True
        else:
            if _strip_empty_skeleton_markers(m.group(0)):
                return True
    return False


def check_project_docs(
    *,
    repo_dir: Path,
    memory_dir: Path,
    scope: str = "auto",
    max_lines: int = 80,
) -> dict[str, Any]:
    """Deterministically lint per-project principles and goals for bloat, placeholders, and structure."""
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
        blocks = _parse_principle_blocks(p_text)
        if not blocks:
            issues.append(
                {
                    "file": str(p_path),
                    "severity": "error",
                    "message": f"{PRINCIPLES_FILENAME} has no numbered principles (P1, P2, ...).",
                }
            )
        else:
            for pid, blines in blocks:
                head_tail = _PRINCIPLE_HEAD_RE.match(blines[0]).group(2) if _PRINCIPLE_HEAD_RE.match(blines[0]) else ""
                if not _strip_empty_skeleton_markers(head_tail):
                    issues.append(
                        {
                            "file": str(p_path),
                            "severity": "error",
                            "message": f"{pid} in {PRINCIPLES_FILENAME} has an empty rule summary.",
                        }
                    )
                if not _has_real_match(_TRADEOFF_LINE_RE, blines):
                    issues.append(
                        {
                            "file": str(p_path),
                            "severity": "error",
                            "message": f"{pid} in {PRINCIPLES_FILENAME} lacks a non-empty Tradeoff clause (e.g. 'Tradeoff: When X vs Y, choose X').",
                        }
                    )
                if not _has_real_match(_CHECK_LINE_RE, blines):
                    issues.append(
                        {
                            "file": str(p_path),
                            "severity": "error",
                            "message": f"{pid} in {PRINCIPLES_FILENAME} lacks a non-empty Check clause.",
                        }
                    )
        if _section_has_nonempty_item(p_text, r"^##\s+Hard\s+Invariants\b") is False:
            issues.append(
                {
                    "file": str(p_path),
                    "severity": "error",
                    "message": f"{PRINCIPLES_FILENAME} has an empty '## Hard Invariants' section.",
                }
            )

    if g_path.is_file():
        g_text = g_path.read_text(encoding="utf-8")
        g_lines_list = g_text.splitlines()
        g_lines = len(g_lines_list)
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
        body_lines = [
            ln for ln in g_lines_list if not re.match(r"^\s*-\s*\*\*(?:Updated|Budget):\*\*", ln, re.IGNORECASE)
        ]
        if not _has_real_match(_METRIC_LINE_RE, body_lines):
            issues.append(
                {
                    "file": str(g_path),
                    "severity": "error",
                    "message": f"{GOALS_FILENAME} has no non-empty Outcome/Metric/Target predicates.",
                }
            )
        if not _has_real_match(_VERIFY_LINE_RE, body_lines):
            issues.append(
                {
                    "file": str(g_path),
                    "severity": "error",
                    "message": f"{GOALS_FILENAME} has no non-empty Verify command or runnable predicate.",
                }
            )
        if _section_has_nonempty_item(g_text, r"^##\s+Priority\s+Order\b") is False:
            issues.append(
                {
                    "file": str(g_path),
                    "severity": "error",
                    "message": f"{GOALS_FILENAME} has an empty '## Priority Order' section.",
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
    worktree_root, canonical_root = _resolve_repo_identity(repo_dir)
    resolved_scope, base_dir, anchor, dir_mode, file_mode = _base_dir_for_scope(
        worktree_root,
        canonical_root,
        memory_dir,
        scope,
        require_anchor_for_auto=True,
    )
    tpl_dir = (
        Path(os.path.abspath(os.path.expanduser(templates_dir)))
        if templates_dir is not None
        else _default_templates_dir()
    )
    tpl_path = tpl_dir / RESEARCH_TEMPLATE
    if not tpl_path.is_file():
        raise FileNotFoundError(f"template not found: {tpl_path}")

    research_dir = base_dir / RESEARCH_DIRNAME
    _reject_symlinks_under(anchor, base_dir)
    _reject_symlinks_under(anchor, research_dir)
    ensure_dir_nofollow(base_dir, mode=dir_mode)
    ensure_dir_nofollow(research_dir, mode=dir_mode)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dest = research_dir / f"{today}-{clean_slug}.md"
    _reject_symlinks_under(anchor, dest)
    if dest.exists() and not force:
        raise FileExistsError(f"research brief already exists (pass --force to overwrite): {dest}")

    heading = (title or "").strip() or clean_slug.replace("-", " ").title()
    project_name = canonical_root.name or _repo_slug(canonical_root)

    # Keep committed/persisted links portable (no absolute local /home/<user>/... leaks)
    if resolved_scope == "repo":
        principles_ref = f".agents/{PRINCIPLES_FILENAME}"
        goals_ref = f".agents/{GOALS_FILENAME}"
    else:
        slug_dir = _repo_slug(canonical_root)
        principles_ref = f"projects/{slug_dir}/{PRINCIPLES_FILENAME}"
        goals_ref = f"projects/{slug_dir}/{GOALS_FILENAME}"

    rendered = _render_template(
        tpl_path.read_text(encoding="utf-8"),
        {
            "PROJECT_NAME": project_name,
            "TITLE": heading,
            "DATE": today,
            "PRINCIPLES_PATH": principles_ref,
            "GOALS_PATH": goals_ref,
        },
    )
    atomic_write_text(dest, rendered, mode=file_mode)

    return {
        "repo_root": str(worktree_root),
        "canonical_root": str(canonical_root),
        "repo_slug": _repo_slug(canonical_root),
        "scope": resolved_scope,
        "brief_path": str(dest),
        "principles_path": str(base_dir / PRINCIPLES_FILENAME),
        "goals_path": str(base_dir / GOALS_FILENAME),
        "principles_ref": principles_ref,
        "goals_ref": goals_ref,
    }
