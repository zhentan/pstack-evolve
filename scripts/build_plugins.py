"""Deterministic self-contained plugin bundler for pstack-evolve (Codex + Antigravity)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

IGNORED_NAMES = frozenset({"__pycache__", ".DS_Store"})
IGNORED_SUFFIXES = (".pyc", ".pyo")

SKILL_DISPLAY_METADATA: dict[str, dict[str, str]] = {
    "memory-init": {
        "display_name": "Memory Init",
        "short_description": "Scaffold private workspace memory, pointer rules, and nightly dreaming",
        "default_prompt": "/memory-init Initialize my private workspace memory repo and nightly dreaming routine",
    },
    "memory-handoff": {
        "display_name": "Memory Handoff",
        "short_description": "Write a concise <=60-line session handoff into private memory",
        "default_prompt": "/memory-handoff Write a concise handoff for the current session",
    },
    "taste": {
        "display_name": "Taste Bar",
        "short_description": "Log rejections into taste.md, capture evals, and run cross-vendor reviews",
        "default_prompt": "/taste review Review this diff against my personal taste bar",
    },
    "dream": {
        "display_name": "Nightly Dream",
        "short_description": "Draft-only cross-harness transcript scan and <=3 cited proposals",
        "default_prompt": "/dream Scan the last 24h of workspace transcripts and draft proposals",
    },
    "dream-review": {
        "display_name": "Dream Review",
        "short_description": "Morning triage, weekly memory hygiene, and 3-layer progress reports",
        "default_prompt": "/dream-review Triage draft proposals and inspect weekly progress",
    },
    "evolve-skill": {
        "display_name": "Evolve Skill",
        "short_description": "Eval-gated Karpathy keep-or-revert hill-climber for single skill files",
        "default_prompt": "/evolve-skill Run eval-gated skill optimization on a target SKILL.md",
    },
    "design-principles": {
        "display_name": "Design Principles",
        "short_description": "Establish, lint, and evaluate durable per-project decision principles",
        "default_prompt": "/design-principles init Establish durable design principles for this project",
    },
    "project-goals": {
        "display_name": "Project Goals",
        "short_description": "Define and measure concrete success predicates for the project and subsystems",
        "default_prompt": "/project-goals init Define measurable project and subsystem goals",
    },
    "empirical-research": {
        "display_name": "Empirical Research",
        "short_description": "Research asks and ideas empirically against project principles, goals, and skills",
        "default_prompt": "/empirical-research Evaluate this ask empirically against project principles and goals",
    },
    "audit-cap": {
        "display_name": "Audit Cap",
        "short_description": "Bounded 2-round cross-vendor audit loop with Loop-Exit Arbiter",
        "default_prompt": "/audit-cap Audit the current changes with cross-vendor verification",
    },
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _format_sorted_json(src_path: Path) -> str:
    data = json.loads(src_path.read_text(encoding="utf-8"))
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _write_text_normalized(dest: Path, text: str, mode: int = 0o644) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    os.chmod(dest, mode)


def _copy_tree_filtered(src_root: Path, dst_root: Path) -> None:
    if src_root.is_symlink() or not src_root.is_dir():
        raise ValueError(f"Expected real directory at {src_root}")
    dst_root.mkdir(parents=True, exist_ok=True)
    os.chmod(dst_root, 0o755)

    for entry in sorted(src_root.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name in IGNORED_NAMES or name.endswith(IGNORED_SUFFIXES):
            continue
        if entry.is_symlink():
            raise ValueError(f"Refusing symlink inside source tree: {entry}")
        target = dst_root / name
        if entry.is_dir():
            _copy_tree_filtered(entry, target)
        elif entry.is_file():
            shutil.copyfile(entry, target)
            src_mode = stat.S_IMODE(entry.stat().st_mode)
            os.chmod(target, 0o755 if (src_mode & 0o111) else 0o644)


def _parse_frontmatter(skill_md: Path) -> dict[str, str]:
    text = skill_md.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    if not match:
        raise ValueError(f"Missing YAML frontmatter in {skill_md}")
    parsed: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        parsed[key.strip()] = val.strip().strip('"').strip("'")
    if not parsed.get("name") or not parsed.get("description"):
        raise ValueError(f"Frontmatter requires name and description in {skill_md}")
    return parsed


def _render_openai_yaml(skill_md: Path) -> str:
    fm = _parse_frontmatter(skill_md)
    skill_name = fm["name"]
    meta = SKILL_DISPLAY_METADATA.get(skill_name, {})
    display_name = meta.get("display_name") or skill_name.replace("-", " ").title()
    short_desc = meta.get("short_description") or fm["description"][:110]
    default_prompt = meta.get("default_prompt") or f"/{skill_name}"
    allow_implicit = fm.get("disable-model-invocation", "").lower() != "true"
    allow_str = "true" if allow_implicit else "false"
    return (
        "interface:\n"
        f"  display_name: {json.dumps(display_name)}\n"
        f"  short_description: {json.dumps(short_desc)}\n"
        f"  default_prompt: {json.dumps(default_prompt)}\n"
        "policy:\n"
        f"  allow_implicit_invocation: {allow_str}\n"
    )


def _reject_symlink_ancestors(root: Path, path: Path) -> None:
    if root.is_symlink():
        raise ValueError(f"Refusing symlinked repo root: {root}")
    try:
        rel = path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Managed path {path} is outside repo root {root}") from exc
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink in managed path: {cur}")


def _stage_skill_dir(skill_dir: Path, dst_skill_dir: Path) -> str:
    if skill_dir.is_symlink() or not skill_dir.is_dir():
        raise ValueError(f"Missing skill directory: {skill_dir}")
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file() or skill_md.is_symlink():
        raise ValueError(f"Missing SKILL.md in {skill_dir}")
    fm = _parse_frontmatter(skill_md)
    if fm["name"] != dst_skill_dir.name:
        raise ValueError(
            f"Skill frontmatter name {fm['name']!r} does not match directory {dst_skill_dir.name!r}"
        )
    _copy_tree_filtered(skill_dir, dst_skill_dir)
    _write_text_normalized(
        dst_skill_dir / "agents" / "openai.yaml",
        _render_openai_yaml(skill_md),
    )
    return skill_dir.name


def _stage_skills(src_skills_dir: Path, dst_skills_dir: Path) -> list[str]:
    if src_skills_dir.is_symlink() or not src_skills_dir.is_dir():
        raise ValueError(f"Missing skills directory: {src_skills_dir}")
    skills: list[str] = []
    for skill_dir in sorted(src_skills_dir.iterdir(), key=lambda p: p.name):
        if skill_dir.name in IGNORED_NAMES or not skill_dir.is_dir():
            continue
        skills.append(_stage_skill_dir(skill_dir, dst_skills_dir / skill_dir.name))
    return skills


def _stage_plugin_shell(
    *,
    stage_dir: Path,
    agy_manifest: Path,
    codex_manifest: Path,
    logo_svg: Path,
) -> None:
    _write_text_normalized(stage_dir / "plugin.json", _format_sorted_json(agy_manifest))
    _write_text_normalized(
        stage_dir / ".codex-plugin" / "plugin.json",
        _format_sorted_json(codex_manifest),
    )
    assets_dir = stage_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(assets_dir, 0o755)
    shutil.copyfile(logo_svg, assets_dir / "logo.svg")
    os.chmod(assets_dir / "logo.svg", 0o644)


def _stage_bundle(repo_root: Path, stage_root: Path) -> dict[str, Any]:
    manifests_dir = repo_root / "core" / "manifests"
    templates_dir = repo_root / "core" / "templates"
    core_pkg_dir = repo_root / "core" / "pstack_evolve"

    # 1. Root Codex marketplace manifest
    _write_text_normalized(
        stage_root / ".agents" / "plugins" / "marketplace.json",
        _format_sorted_json(manifests_dir / "marketplace.json"),
    )

    # 2. plugins/evolve/
    evolve_stage = stage_root / "plugins" / "evolve"
    _stage_plugin_shell(
        stage_dir=evolve_stage,
        agy_manifest=manifests_dir / "evolve-agy.json",
        codex_manifest=manifests_dir / "evolve-codex.json",
        logo_svg=manifests_dir / "evolve-logo.svg",
    )
    _copy_tree_filtered(templates_dir, evolve_stage / "schema" / "templates")
    _copy_tree_filtered(core_pkg_dir, evolve_stage / "lib" / "pstack_evolve")
    evolve_skills = _stage_skills(repo_root / "core" / "skills" / "evolve", evolve_stage / "skills")

    # 3. plugins/audit-cap/
    audit_stage = stage_root / "plugins" / "audit-cap"
    _stage_plugin_shell(
        stage_dir=audit_stage,
        agy_manifest=manifests_dir / "audit-cap-agy.json",
        codex_manifest=manifests_dir / "audit-cap-codex.json",
        logo_svg=manifests_dir / "audit-cap-logo.svg",
    )
    audit_skill = _stage_skill_dir(
        repo_root / "core" / "skills" / "audit-cap",
        audit_stage / "skills" / "audit-cap",
    )

    return {
        "evolve_skills": evolve_skills,
        "audit_cap_skills": [audit_skill],
    }


def _collect_tree_hashes(
    base_dir: Path,
    rel_prefix: str,
    *,
    ignore_bytecode: bool,
) -> dict[str, str]:
    hashes: dict[str, str] = {}
    if not base_dir.exists():
        return hashes
    if base_dir.is_symlink():
        raise RuntimeError(f"Symlink found at managed target {base_dir}")
    if base_dir.is_file():
        hashes[rel_prefix] = _sha256_file(base_dir)
        return hashes

    for root, dirs, files in os.walk(base_dir, followlinks=False):
        root_path = Path(root)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if ignore_bytecode and d in IGNORED_NAMES:
                continue
            d_path = root_path / d
            if d_path.is_symlink():
                raise RuntimeError(f"Symlink directory found in managed bundle: {d_path}")
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for f in sorted(files):
            if ignore_bytecode and (f in IGNORED_NAMES or f.endswith(IGNORED_SUFFIXES)):
                continue
            f_path = root_path / f
            if f_path.is_symlink():
                raise RuntimeError(f"Symlink file found in managed bundle: {f_path}")
            rel = f_path.relative_to(base_dir).as_posix()
            hashes[f"{rel_prefix}/{rel}"] = _sha256_file(f_path)
    return hashes


def _collect_managed_hashes(root: Path, *, ignore_bytecode: bool) -> dict[str, str]:
    merged: dict[str, str] = {}
    for rel in (
        ".agents/plugins/marketplace.json",
        "plugins/evolve",
        "plugins/audit-cap",
    ):
        merged.update(_collect_tree_hashes(root / rel, rel, ignore_bytecode=ignore_bytecode))
    return merged


def _swap_file_atomic(src: Path, dest: Path, *, root: Path) -> None:
    _reject_symlink_ancestors(root, dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.tmp-", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as fh:
            fh.write(src.read_bytes())
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _swap_dir_clean(src: Path, dest: Path, *, root: Path) -> None:
    _reject_symlink_ancestors(root, dest)
    if dest.exists() and not dest.is_dir():
        raise ValueError(f"Expected directory at managed plugin path: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = Path(tempfile.mkdtemp(prefix=f".{dest.name}.new-", dir=str(dest.parent)))
    os.chmod(tmp_dest, 0o755)
    shutil.copytree(src, tmp_dest, dirs_exist_ok=True)
    backup: Path | None = None
    try:
        if dest.exists():
            backup = Path(tempfile.mkdtemp(prefix=f".{dest.name}.old-", dir=str(dest.parent)))
            backup.rmdir()
            os.replace(dest, backup)
        os.replace(tmp_dest, dest)
    except BaseException:
        if backup is not None and backup.exists() and not dest.exists():
            os.replace(backup, dest)
        if tmp_dest.exists():
            shutil.rmtree(tmp_dest, ignore_errors=True)
        raise
    else:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def build_plugins(*, repo_root: Path, check: bool = False) -> dict[str, Any]:
    """Build or verify deterministic self-contained plugins and Codex marketplace."""
    root = Path(os.path.abspath(os.path.expanduser(repo_root)))
    if root.is_symlink():
        raise ValueError(f"Refusing symlinked repo root: {root}")
    if not (root / "core").is_dir():
        raise FileNotFoundError(f"core/ directory not found under {root}")

    with tempfile.TemporaryDirectory() as td:
        stage_root = Path(td) / "stage"
        meta = _stage_bundle(root, stage_root)
        expected_hashes = _collect_managed_hashes(stage_root, ignore_bytecode=False)

        if check:
            actual_hashes = _collect_managed_hashes(root, ignore_bytecode=True)
            missing = sorted(set(expected_hashes) - set(actual_hashes))
            extra = sorted(set(actual_hashes) - set(expected_hashes))
            mismatched = sorted(
                k for k in (set(expected_hashes) & set(actual_hashes))
                if expected_hashes[k] != actual_hashes[k]
            )
            if missing or extra or mismatched:
                parts: list[str] = []
                if missing:
                    parts.append(f"missing={missing[:5]}")
                if extra:
                    parts.append(f"extra={extra[:5]}")
                if mismatched:
                    parts.append(f"mismatched={mismatched[:5]}")
                raise RuntimeError(
                    "Plugin bundle drift detected ("
                    + "; ".join(parts)
                    + "). Run `python3 scripts/build_plugins.py` to regenerate."
                )
            return {
                "ok": True,
                "check": True,
                "file_count": len(expected_hashes),
                "hashes": expected_hashes,
                **meta,
            }

        _swap_file_atomic(
            stage_root / ".agents" / "plugins" / "marketplace.json",
            root / ".agents" / "plugins" / "marketplace.json",
            root=root,
        )
        _swap_dir_clean(stage_root / "plugins" / "evolve", root / "plugins" / "evolve", root=root)
        _swap_dir_clean(stage_root / "plugins" / "audit-cap", root / "plugins" / "audit-cap", root=root)

        return {
            "ok": True,
            "check": False,
            "file_count": len(expected_hashes),
            "hashes": expected_hashes,
            **meta,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build or drift-check self-contained pstack-evolve and pstack-audit-cap bundles."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root containing core/ (default: repo root).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify generated plugins/ and .agents/ match core/ without writing.",
    )
    args = parser.parse_args(argv)
    try:
        res = build_plugins(repo_root=args.repo_root, check=args.check)
    except (RuntimeError, ValueError, FileNotFoundError, OSError) as exc:
        print(f"build_plugins: {exc}", file=sys.stderr)
        return 1
    summary = {
        "ok": res["ok"],
        "check": res["check"],
        "file_count": res["file_count"],
        "evolve_skills": res["evolve_skills"],
        "audit_cap_skills": res["audit_cap_skills"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
