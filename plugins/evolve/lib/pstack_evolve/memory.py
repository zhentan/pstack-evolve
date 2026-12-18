"""Idempotent scaffolder for the private pstack-evolve git memory repository."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .pointer import atomic_write_text, ensure_dir_nofollow, reject_symlink_chain

DEFAULT_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

MEMORY_SUBDIRS = (
    "people",
    "projects",
    "handoffs",
    "proposed",
    "proposed/archive",
    "metrics",
    "reports",
    "skills",
    "evals",
)
CORE_TEMPLATES = (
    "README.md",
    "me.md",
    "voice.md",
    "facts.md",
    "decisions.md",
    "taste.md",
    "inbox.md",
)
DEFAULT_GITIGNORE = ".DS_Store\n*.tmp\n*.bak\neval-runs/\n__pycache__/\n"


def _ensure_git_repo(memory_dir: Path) -> bool:
    """Initialize private git repo on branch `main` with an initial local commit if absent."""
    if (memory_dir / ".git").exists():
        return False
    subprocess.run(
        ["git", "-C", str(memory_dir), "init", "-b", "main"],
        check=True,
        capture_output=True,
        text=True,
    )
    for key, fallback in (("user.name", "pstack-evolve"), ("user.email", "pstack-evolve@local")):
        probe = subprocess.run(
            ["git", "-C", str(memory_dir), "config", "--get", key],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0 or not probe.stdout.strip():
            subprocess.run(
                ["git", "-C", str(memory_dir), "config", key, fallback],
                check=True,
                capture_output=True,
                text=True,
            )
    subprocess.run(
        ["git", "-C", str(memory_dir), "add", "-A"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-C", str(memory_dir), "commit", "-m", "chore(memory): initialize private pstack-evolve memory"],
        check=True,
        capture_output=True,
        text=True,
    )
    return True


def _seed_project_cards(
    memory_dir: Path,
    projects_root: Path,
    template_path: Path,
    today: str,
) -> list[str]:
    seeded: list[str] = []
    if not projects_root.is_dir() or projects_root.is_symlink():
        return seeded
    tpl = template_path.read_text(encoding="utf-8")
    for child in sorted(projects_root.iterdir()):
        name = child.name
        if name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        child_abs = Path(os.path.abspath(child))
        if child_abs == memory_dir or memory_dir in child_abs.parents:
            continue
        if not (child / ".git").exists():
            continue
        dest = memory_dir / "projects" / f"{name}.md"
        if dest.is_symlink():
            raise ValueError(f"refusing symlink inside memory repo: {dest}")
        if dest.exists():
            continue
        rendered = (
            tpl.replace("{{PROJECT_NAME}}", name)
            .replace("{{PROJECT_PATH}}", str(child.resolve()))
            .replace("{{DATE}}", today)
        )
        atomic_write_text(dest, rendered, mode=0o600)
        seeded.append(name)
    return seeded


def init_memory_repo(
    *,
    memory_dir: Path,
    projects_root: Path,
    templates_dir: Path | None = None,
    seed_projects: bool = True,
) -> dict[str, Any]:
    """Idempotently scaffold the private memory git repo with 0700 dirs and 0600 files."""
    mem_abs = reject_symlink_chain(memory_dir)
    proot_abs = Path(os.path.abspath(os.path.expanduser(projects_root)))
    tpl_dir = (
        Path(os.path.abspath(os.path.expanduser(templates_dir)))
        if templates_dir is not None
        else DEFAULT_TEMPLATES_DIR
    )
    if not tpl_dir.is_dir():
        raise ValueError(f"templates directory not found: {tpl_dir}")

    ensure_dir_nofollow(mem_abs, mode=0o700)

    created_dirs: list[str] = []
    for rel in MEMORY_SUBDIRS:
        sub = mem_abs / rel
        if not sub.exists():
            created_dirs.append(rel)
        ensure_dir_nofollow(sub, mode=0o700)

    created_files: list[str] = []
    gitignore = mem_abs / ".gitignore"
    if gitignore.is_symlink():
        raise ValueError(f"refusing symlink inside memory repo: {gitignore}")
    if not gitignore.exists():
        atomic_write_text(gitignore, DEFAULT_GITIGNORE, mode=0o600)
        created_files.append(".gitignore")

    for name in CORE_TEMPLATES:
        dest = mem_abs / name
        if dest.is_symlink():
            raise ValueError(f"refusing symlink inside memory repo: {dest}")
        if not dest.exists():
            src = tpl_dir / name
            atomic_write_text(dest, src.read_text(encoding="utf-8"), mode=0o600)
            created_files.append(name)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    seeded_projects: list[str] = []
    if seed_projects:
        seeded_projects = _seed_project_cards(
            mem_abs, proot_abs, tpl_dir / "project-template.md", today
        )

    git_initialized = _ensure_git_repo(mem_abs)

    return {
        "memory_dir": str(mem_abs),
        "projects_root": str(proot_abs),
        "created_dirs": created_dirs,
        "created_files": created_files,
        "seeded_projects": seeded_projects,
        "git_initialized": git_initialized,
    }
