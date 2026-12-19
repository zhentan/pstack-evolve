#!/usr/bin/env python3
"""Run isolated, parallelizable multi-harness (agy|codex) benchmarks inside disposable Docker containers.

Zero host mutation:
- Never modifies host ~/.gemini/ or host $CODEX_HOME.
- Never mounts task holdout/ directories or private workspace memory (unless --memory-dir is passed).
- Supports personal subscriptions via `--auth-mode oauth-volume` (read-only Antigravity OAuth volume
  + read-only host Codex auth snapshot) and `--auth-mode api-key` for CI.
- Exports container sessions/transcripts into `<out-dir>/codex_sessions/` or `<out-dir>/app_data/brain/`
  and scrubs all auth artifacts in `finally:` so credentials never remain under out_dir.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from benchmarks.lib.common import (
    copy_tree_nofollow,
    lint_arm_blind_label,
    lint_prompt,
    measure_plugin_tree,
    render_task_prompt,
    resolve_task_dir,
    resolve_tasks_dir,
    scrub_credentials,
)
from benchmarks.score_run import score_run
from core.pstack_evolve.adapters.codex import resolve_codex_home
from core.pstack_evolve.pointer import (
    DEFAULT_CODEX_MAX_THREADS,
    render_codex_auto_block,
    validate_codex_max_threads,
)

DEFAULT_IMAGE = "agy-pstack-bench:latest"
DEFAULT_AUTH_VOLUME = "agy-bench-auth"
DEFAULT_CODEX_MODEL = "gpt-6.2-astra"
DEFAULT_AGY_MODEL = "gemini-4-neon-xhigh"
DOCKERFILE_DIR = BENCH_DIR / "docker"

ZERO_CLAUDE_MODELS_MD = """---
trigger: always_on
description: pstack per-role model choices for Antigravity (symmetric Gemini + Codex benchmark profile)
---
# Symmetric Gemini + Codex benchmark model configuration.
# defaults: agy-1
# budget: large (unlimited)
feature, refactoring: gemini-4-neon-xhigh
bug-fix: gemini-4-neon-xhigh
perf-issue: gemini-4-neon-xhigh
hillclimb: gemini-4-neon-xhigh
judgment and prose: gemini-4-neon-xhigh
swarm workers: gemini-4-neon-xhigh
arena runners: gemini-4-neon-xhigh, codex:gpt-6.2-astra:xhigh
arena cross-judge pool: gemini-4-neon-xhigh, codex:gpt-6.2-astra:xhigh
interrogate reviewers: gemini-4-neon-xhigh, codex:gpt-6.2-astra:xhigh
loop-exit arbiter: gemini-4-neon-xhigh
"""

THREE_VENDOR_MODELS_MD = """---
trigger: always_on
description: pstack per-role model choices for Antigravity (3-vendor benchmark profile)
---
# 3-vendor benchmark model configuration (Claude + Gemini + Codex).
# defaults: agy-1
# budget: large (unlimited)
feature, refactoring: claude-opus-5-5-high
bug-fix: claude-opus-5-5-high
perf-issue: claude-opus-5-5-high
hillclimb: claude-opus-5-5-high
judgment and prose: claude-opus-5-5-high
swarm workers: claude-opus-5-5-high
arena runners: claude-opus-5-5-high, gemini-4-neon-xhigh, codex:gpt-6.2-astra:xhigh
arena cross-judge pool: claude-opus-5-5-high, gemini-4-neon-xhigh, codex:gpt-6.2-astra:xhigh
interrogate reviewers: claude-opus-5-5-high, gemini-4-neon-xhigh, codex:gpt-6.2-astra:xhigh
loop-exit arbiter: gemini-4-neon-xhigh
"""

UMASK_RE = re.compile(r"^[0-7]{3,4}$", re.ASCII)
_PROC_UMASK_RE = re.compile(r"^Umask:\s*([0-7]{3,4})\s*$", re.MULTILINE)
_UMASK_LOCK = threading.Lock()
_SHA_LIKE_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def render_pstack_models(profile: str, *, host_models_path: Path | None = None) -> str:
    if profile == "zero-claude":
        return ZERO_CLAUDE_MODELS_MD
    if profile == "3-vendor":
        return THREE_VENDOR_MODELS_MD
    if profile == "host":
        src = host_models_path or (Path.home() / ".gemini" / "config" / "rules" / "pstack-models.md")
        if not src.is_file():
            raise FileNotFoundError(f"Host pstack-models.md not found: {src}")
        return src.read_text(encoding="utf-8")
    raise ValueError(f"Unknown models profile {profile!r}; expected zero-claude, 3-vendor, or host")


def build_container_settings(*, auth_mode: str, container_repo: str) -> dict[str, Any]:
    """Generate Antigravity CLI settings.json for a disposable benchmark container."""
    cfg: dict[str, Any] = {
        "agentMode": "accept-edits",
        "toolPermission": "always-proceed",
        "artifactReviewPolicy": "always-proceed",
        "trustedWorkspaces": [container_repo],
        "permissions": {
            "deny": [
                "write_file(/usr/local/bin/agy)",
                "write_file(/usr/local/bin/codex)",
                "command(git push)",
            ]
        },
    }
    if auth_mode == "api-key":
        cfg["modelProvider"] = "gemini"
    return cfg


def build_container_codex_config(
    *,
    auth_mode: str = "oauth-volume",
    model: str = DEFAULT_CODEX_MODEL,
    reasoning_effort: str | None = "xhigh",
    sandbox_mode: str = "workspace-write",
    container_repo: str | None = None,
    marketplaces: Mapping[str, str] | None = None,
    enabled_plugins: Sequence[str] = (),
    max_threads: int | None = None,
) -> str:
    """Render an isolated Codex config.toml with network-enabled sandbox and trusted workspace."""
    if sandbox_mode not in ("workspace-write", "danger-full-access", "read-only"):
        raise ValueError(f"Unsupported codex sandbox_mode: {sandbox_mode!r}")
    if max_threads is not None:
        if isinstance(max_threads, bool) or not isinstance(max_threads, int) or not (1 <= max_threads <= 128):
            raise ValueError(f"Unsupported codex max_threads: {max_threads!r} (expected int in 1..128)")
    lines = ['cli_auth_credentials_store = "file"']
    if auth_mode == "oauth-volume":
        lines.append('forced_login_method = "chatgpt"')
    lines.append(f"model = {json.dumps(model)}")
    if reasoning_effort:
        lines.append(f"model_reasoning_effort = {json.dumps(reasoning_effort)}")
    lines.extend(
        [
            'approval_policy = "never"',
            f"sandbox_mode = {json.dumps(sandbox_mode)}",
            "",
            "[sandbox_workspace_write]",
            "network_access = true",
        ]
    )
    if max_threads is not None:
        lines.extend(
            [
                "",
                "[agents]",
                f"max_concurrent_threads_per_session = {max_threads}",
            ]
        )
    if container_repo:
        lines.extend(
            [
                "",
                f"[projects.{json.dumps(container_repo)}]",
                'trust_level = "trusted"',
            ]
        )
    if marketplaces:
        for mkt_name in sorted(marketplaces):
            key_expr = mkt_name if _TOML_BARE_KEY_RE.fullmatch(mkt_name) else json.dumps(mkt_name)
            lines.extend(
                [
                    "",
                    f"[marketplaces.{key_expr}]",
                    'source_type = "local"',
                    f"source = {json.dumps(marketplaces[mkt_name])}",
                ]
            )
    for plugin_id in enabled_plugins:
        lines.extend(
            [
                "",
                f"[plugins.{json.dumps(plugin_id)}]",
                "enabled = true",
            ]
        )
    return "\n".join(lines) + "\n"


def parse_stream_json(text: str) -> dict[str, Any]:
    """Extract conversation_id, terminal status, duration_seconds, and usage from agy stream-json output."""
    cid = ""
    status = "UNKNOWN"
    duration_s: float | None = None
    num_turns: int | None = None
    usage: dict[str, Any] = {}
    error = ""
    for raw in text.splitlines():
        s = raw.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("conversation_id") and not cid:
            cid = str(obj["conversation_id"])
        ev = obj.get("event")
        if ev == "result" and isinstance(obj.get("result"), dict):
            res = obj["result"]
            cid = str(res.get("conversation_id") or cid)
            status = str(res.get("status") or status)
            if res.get("duration_seconds") is not None:
                duration_s = float(res["duration_seconds"])
            if res.get("num_turns") is not None:
                num_turns = int(res["num_turns"])
            if isinstance(res.get("usage"), dict):
                usage = res["usage"]
            if res.get("error"):
                error = str(res["error"])
        elif "status" in obj and "response" in obj and ev is None:
            cid = str(obj.get("conversation_id") or cid)
            status = str(obj.get("status") or status)
            if obj.get("duration_seconds") is not None:
                duration_s = float(obj["duration_seconds"])
            if obj.get("num_turns") is not None:
                num_turns = int(obj["num_turns"])
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            if obj.get("error"):
                error = str(obj["error"])
    return {
        "conversation_id": cid,
        "status": status,
        "duration_seconds": duration_s,
        "num_turns": num_turns,
        "usage": usage,
        "error": error,
    }


def parse_codex_stream_json(text: str, *, exit_code: int = 0) -> dict[str, Any]:
    """Extract thread_id, turn count, status, usage, and error from `codex exec --json` stdout."""
    thread_id = ""
    turns_started = 0
    turns_completed = 0
    failed_msg = ""
    usage_totals = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    saw_usage = False

    for raw in text.splitlines():
        s = raw.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ev_type = obj.get("type")
        if ev_type == "thread.started" and obj.get("thread_id"):
            thread_id = str(obj["thread_id"])
        elif ev_type == "turn.started":
            turns_started += 1
        elif ev_type == "turn.completed":
            turns_completed += 1
            u = obj.get("usage")
            if isinstance(u, dict):
                saw_usage = True
                usage_totals["input_tokens"] += int(u.get("input_tokens") or 0)
                usage_totals["cached_input_tokens"] += int(
                    u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0
                )
                usage_totals["output_tokens"] += int(u.get("output_tokens") or 0)
        elif ev_type == "turn.failed":
            err = obj.get("error")
            if isinstance(err, dict):
                failed_msg = str(err.get("message") or json.dumps(err))
            elif err:
                failed_msg = str(err)
            elif obj.get("message"):
                failed_msg = str(obj["message"])
        elif ev_type == "error" and obj.get("message"):
            failed_msg = str(obj["message"])

    if failed_msg or exit_code != 0:
        status = "FAILED"
    elif turns_completed > 0:
        status = "COMPLETED"
    else:
        status = "UNKNOWN"

    return {
        "conversation_id": thread_id,
        "status": status,
        "duration_seconds": None,
        "num_turns": max(turns_completed, turns_started) or None,
        "usage": usage_totals if saw_usage else {},
        "error": failed_msg,
    }


def resolve_container_umask(
    explicit: str | int | None = None,
    *,
    proc_status_path: Path | None = None,
) -> str:
    """Return a validated 4-digit octal umask string, defaulting to the host process umask."""
    if explicit is not None:
        if isinstance(explicit, bool):
            raise ValueError(f"Invalid container_umask: {explicit!r}")
        if isinstance(explicit, int):
            if not (0 <= explicit <= 0o777):
                raise ValueError(f"Invalid container_umask integer: {explicit!r}")
            return f"{explicit:04o}"
        raw = str(explicit).strip()
        if not UMASK_RE.fullmatch(raw):
            raise ValueError(f"Invalid container_umask {explicit!r}; expected 3-4 octal digits (e.g. '0002')")
        val = int(raw, 8)
        if not (0 <= val <= 0o777):
            raise ValueError(f"Invalid container_umask octal range: {explicit!r}")
        return f"{val:04o}"

    status_path = proc_status_path or Path("/proc/self/status")
    try:
        m = _PROC_UMASK_RE.search(status_path.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return f"{int(m.group(1), 8):04o}"
    except OSError:
        pass

    with _UMASK_LOCK:
        cur = os.umask(0o002)
        os.umask(cur)
    return f"{cur:04o}"


def _resolve_binary(
    explicit: Path | None,
    name: str,
    fallbacks: Sequence[Path],
    *,
    required: bool = True,
) -> Path | None:
    if explicit is not None:
        p = Path(os.path.expanduser(str(explicit))).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Missing binary for {name}: {explicit}")
        return p
    found = shutil.which(name)
    if found:
        return Path(found).resolve()
    for fb in fallbacks:
        if fb.is_file():
            return fb.resolve()
    if required:
        raise FileNotFoundError(f"Could not locate {name!r} binary on host")
    return None


def _resolve_codex_binary(explicit: Path | None = None) -> Path | None:
    """Resolve the real Codex CLI binary, skipping codex-account PATH shims."""
    if explicit is not None:
        p = Path(os.path.expanduser(str(explicit))).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Missing binary for codex: {explicit}")
        if p.name == "codex-account":
            raise ValueError(f"Refusing codex-account shim as codex_bin: {explicit}")
        return p
    candidates: list[Path] = []
    for directory in os.get_exec_path():
        found = shutil.which("codex", path=directory or ".")
        if found:
            candidates.append(Path(found))
    candidates.extend(
        [
            Path("/home/linuxbrew/.linuxbrew/bin/codex"),
            Path.home() / ".local" / "bin" / "codex",
        ]
    )
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if not resolved.is_file() or resolved.name == "codex-account":
            continue
        return resolved
    return None


def _codex_binary_mounts(resolved_codex: Path) -> list[str]:
    """Build read-only bind mounts for codex and sibling helper binaries (e.g. codex-code-mode-host)."""
    mounts = ["-v", f"{resolved_codex}:/usr/local/bin/codex:ro"]
    parent = resolved_codex.parent
    if parent.is_dir():
        for sib in sorted(parent.glob("codex-*")):
            if sib.name == "codex-account":
                continue
            try:
                sib_res = sib.resolve()
            except OSError:
                continue
            if sib_res.is_file() and os.access(sib_res, os.X_OK):
                mounts.extend(["-v", f"{sib_res}:/usr/local/bin/{sib.name}:ro"])
    return mounts


def resolve_host_codex_dir(
    *,
    explicit_dir: Path | None = None,
    codex_account: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    codex_account_bin: Path | None = None,
) -> tuple[Path | None, str]:
    """Resolve host Codex credentials dir (read-only) via core.pstack_evolve.adapters.codex."""
    return resolve_codex_home(
        explicit_dir=explicit_dir,
        codex_account=codex_account,
        env=env,
        home=home,
        codex_account_bin=codex_account_bin,
        require_auth=True,
    )


def _has_codex_auth_file(host_codex_dir: Path | None) -> bool:
    if host_codex_dir is None or host_codex_dir.is_symlink() or not host_codex_dir.is_dir():
        return False
    auth_src = host_codex_dir / "auth.json"
    return auth_src.is_file() and not auth_src.is_symlink()


def _stage_codex_auth_file(host_codex_dir: Path | None, codex_stage_dir: Path) -> bool:
    """Copy ONLY auth.json (mode 0600) into ephemeral staging dir; never mutate host."""
    if not _has_codex_auth_file(host_codex_dir):
        return False
    assert host_codex_dir is not None
    auth_src = host_codex_dir / "auth.json"
    codex_stage_dir.mkdir(parents=True, exist_ok=True)
    auth_dst = codex_stage_dir / "auth.json"
    shutil.copy2(auth_src, auth_dst)
    os.chmod(auth_dst, 0o600)
    return True


def _split_hash_ref(part: str) -> tuple[str, str | None]:
    if "#" in part:
        src, ref = part.split("#", 1)
        src = src.strip()
        ref = ref.strip() or None
        return src, ref
    return part.strip(), None


def _looks_like_source(token: str) -> bool:
    base = token.split("#", 1)[0].strip()
    if not base:
        return False
    if "/" in base or "://" in base:
        return True
    p = Path(os.path.expanduser(base))
    return p.exists()


def _parse_marketplace_spec(raw: str) -> tuple[str, str | None, str | None]:
    """Parse '<source>@<plugin>', '<source>@<sha>@<plugin>', '<plugin>@<source>', etc."""
    text = str(raw).strip()
    if not text:
        raise ValueError("Empty codex marketplace plugin specification")
    parts = [p.strip() for p in text.split("@")]
    if any(not p for p in parts):
        raise ValueError(f"Invalid codex marketplace plugin spec: {raw!r}")

    if len(parts) == 1:
        src, ref = _split_hash_ref(parts[0])
        if not src:
            raise ValueError(f"Invalid codex marketplace plugin spec: {raw!r}")
        return src, ref, None

    if len(parts) == 2:
        a, b = parts
        a_is_src = _looks_like_source(a)
        b_is_src = _looks_like_source(b)
        if a_is_src and not b_is_src:
            src, ref = _split_hash_ref(a)
            if ref is None and _SHA_LIKE_RE.fullmatch(b):
                return src, b, None
            return src, ref, None if b == "*" else b
        if b_is_src and not a_is_src:
            src, ref = _split_hash_ref(b)
            return src, ref, None if a == "*" else a
        raise ValueError(f"Ambiguous marketplace plugin spec {raw!r}; expected '<source>@<plugin>'")

    if len(parts) == 3:
        a, b, c = parts
        if _looks_like_source(a):
            src, ref = _split_hash_ref(a)
            return src, ref or b, None if c == "*" else c
        if _looks_like_source(b):
            src, ref = _split_hash_ref(b)
            return src, ref or c, None if a == "*" else a
        raise ValueError(f"Ambiguous 3-part marketplace plugin spec: {raw!r}")

    raise ValueError(f"Too many '@' segments in marketplace plugin spec: {raw!r}")


def _extract_git_tree_archive(repo_dir: Path, ref: str, dest_dir: Path) -> str:
    """Safely extract exact commit `ref` from `repo_dir` via git archive (refusing symlinks/escapes)."""
    if not ref or not ref.strip() or ref.lstrip().startswith("-") or "\x00" in ref:
        raise ValueError(f"Unsafe marketplace ref: {ref!r}")
    rev_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if rev_proc.returncode != 0 or not rev_proc.stdout.strip():
        raise RuntimeError(
            f"Cannot resolve commit ref {ref!r} in marketplace repo {repo_dir}: {rev_proc.stderr.strip()}"
        )
    resolved_sha = rev_proc.stdout.strip()

    arch_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "archive", "--format=tar", resolved_sha],
        capture_output=True,
        check=False,
    )
    if arch_proc.returncode != 0:
        raise RuntimeError(
            f"git archive failed for {repo_dir}@{resolved_sha}: "
            f"{arch_proc.stderr.decode('utf-8', errors='replace').strip()}"
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(arch_proc.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise ValueError(f"Refusing symlink/hardlink inside archived marketplace repo: {member.name}")
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Refusing unsafe archive path: {member.name}")
            target = (dest_dir / rel).resolve()
            if target != dest_resolved and not target.is_relative_to(dest_resolved):
                raise ValueError(f"Archive path escapes destination: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise RuntimeError(f"Failed to read archive member {member.name}")
                with extracted, open(target, "wb") as fout:
                    shutil.copyfileobj(extracted, fout)
                os.chmod(target, 0o755 if (member.mode & 0o111) else 0o644)
    return resolved_sha


def _materialize_marketplace_source(
    source: str,
    ref: str | None,
    checkout_dir: Path,
) -> tuple[str, str]:
    """Materialize a local or pinned remote marketplace repo cleanly into checkout_dir."""
    if ref is not None and (not ref.strip() or ref.lstrip().startswith("-") or "\x00" in ref):
        raise ValueError(f"Unsafe marketplace ref: {ref!r}")
    expanded = os.path.expanduser(source)
    local_cand = Path(expanded)
    if local_cand.exists() or source.startswith(("/", "./", "../", "~")):
        if local_cand.is_symlink():
            raise ValueError(f"Refusing symlinked marketplace source: {source}")
        if not local_cand.is_dir():
            raise FileNotFoundError(f"Marketplace source directory not found: {source}")
        src_resolved = local_cand.resolve()
        if ref is not None:
            resolved_sha = _extract_git_tree_archive(src_resolved, ref, checkout_dir)
            return str(src_resolved), resolved_sha
        resolved_sha = ""
        if (src_resolved / ".git").exists():
            head_proc = subprocess.run(
                ["git", "-C", str(src_resolved), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            if head_proc.returncode == 0:
                resolved_sha = head_proc.stdout.strip()
        copy_tree_nofollow(src_resolved, checkout_dir)
        return str(src_resolved), resolved_sha

    if source.startswith("-"):
        raise ValueError(f"Unsafe marketplace source: {source!r}")
    if "://" in source:
        if not source.startswith(("https://", "file://")):
            raise ValueError(f"Unsupported marketplace URL scheme (expected https:// or file://): {source!r}")
        clone_url = source
    elif _GITHUB_SLUG_RE.fullmatch(source):
        clone_url = f"https://github.com/{source}.git"
    else:
        raise ValueError(f"Unrecognized marketplace source {source!r}")

    with tempfile.TemporaryDirectory(prefix="pstack-mkt-clone-") as tmp_git:
        clone_path = Path(tmp_git) / "repo"
        subprocess.run(
            ["git", "clone", "--no-checkout", clone_url, str(clone_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        target_ref = ref or "HEAD"
        if ref is not None:
            rev_try = subprocess.run(
                ["git", "-C", str(clone_path), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if rev_try.returncode != 0:
                subprocess.run(
                    ["git", "-C", str(clone_path), "fetch", "--depth", "1", "--", "origin", ref],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                target_ref = "FETCH_HEAD"
        resolved_sha = _extract_git_tree_archive(clone_path, target_ref, checkout_dir)
    return clone_url, resolved_sha


def _read_codex_plugin_meta(plugin_dir: Path, fallback_name: str) -> tuple[str, str]:
    manifest = plugin_dir / ".codex-plugin" / "plugin.json"
    if manifest.is_symlink():
        raise ValueError(f"Refusing symlinked Codex plugin manifest: {manifest}")
    if manifest.is_file():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            name = str(data.get("name") or fallback_name).strip() or fallback_name
            version = str(data.get("version") or "local").strip() or "local"
            return name, version
    return fallback_name, "local"


def _ensure_codex_plugin_manifest(plugin_dst: Path, name: str, version: str) -> None:
    manifest_dir = plugin_dst / ".codex-plugin"
    manifest_path = manifest_dir / "plugin.json"
    if manifest_path.is_file():
        return
    manifest_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"name": name, "version": version}
    if (plugin_dst / "skills").is_dir():
        payload["skills"] = "./skills/"
    manifest_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _detect_parent_marketplace(plugin_dir: Path) -> tuple[str, str] | None:
    resolved = plugin_dir.resolve()
    for ancestor in resolved.parents:
        mkt_file = ancestor / ".agents" / "plugins" / "marketplace.json"
        if not mkt_file.is_file() or mkt_file.is_symlink():
            continue
        try:
            data = json.loads(mkt_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        mkt_name = str(data.get("name") or "").strip()
        if not mkt_name:
            continue
        for entry in data.get("plugins") or []:
            if not isinstance(entry, dict):
                continue
            src_obj = entry.get("source")
            rel = src_obj.get("path") if isinstance(src_obj, dict) else None
            if not isinstance(rel, str):
                continue
            cand = (ancestor / rel).resolve()
            if cand == resolved:
                pname = str(entry.get("name") or resolved.name).strip() or resolved.name
                return mkt_name, pname
    return None


def _validate_codex_stage_segment(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or not value.strip()
        or value != value.strip()
        or value.startswith(".")
        or "/" in value
        or "\\" in value
        or ".." in value
        or "\x00" in value
    ):
        raise ValueError(f"Unsafe Codex staging {label}: {value!r}")
    return value


def _stage_one_codex_plugin_into(
    *,
    src_plugin_dir: Path,
    codex_stage_dir: Path,
    mkt_name: str,
    plugin_name: str,
    version: str,
    mkt_registry: dict[str, dict[str, Any]],
    seen_selectors: set[str],
    source_desc: str,
    resolved_sha: str,
) -> dict[str, Any]:
    mkt_name = _validate_codex_stage_segment(mkt_name, "marketplace name")
    plugin_name = _validate_codex_stage_segment(plugin_name, "plugin name")
    version = _validate_codex_stage_segment(version, "plugin version")

    selector = f"{plugin_name}@{mkt_name}"
    if selector in seen_selectors:
        raise ValueError(f"Duplicate Codex plugin selector staged: {selector!r}")
    seen_selectors.add(selector)

    stage_resolved = codex_stage_dir.resolve()
    mkt_root = codex_stage_dir / "plugins" / "marketplaces" / mkt_name
    mkt_plugin_dst = mkt_root / "plugins" / plugin_name
    cache_dst = codex_stage_dir / "plugins" / "cache" / mkt_name / plugin_name / version
    for dst_label, dst in (("marketplace plugin", mkt_plugin_dst), ("cache", cache_dst)):
        dst_res = dst.resolve()
        if dst_res == stage_resolved or not dst_res.is_relative_to(stage_resolved):
            raise ValueError(f"Unsafe Codex staging {dst_label} path escapes stage root: {dst}")

    copy_tree_nofollow(src_plugin_dir, mkt_plugin_dst)
    _ensure_codex_plugin_manifest(mkt_plugin_dst, plugin_name, version)
    copy_tree_nofollow(mkt_plugin_dst, cache_dst)

    mkt_state = mkt_registry.setdefault(mkt_name, {"name": mkt_name, "plugins": []})
    mkt_state["plugins"].append(
        {
            "name": plugin_name,
            "source": {"source": "local", "path": f"./plugins/{plugin_name}"},
        }
    )

    metrics = measure_plugin_tree(cache_dst)
    return {
        "plugin": plugin_name,
        "marketplace": mkt_name,
        "selector": selector,
        "version": version,
        "source": source_desc,
        "resolved_sha": resolved_sha,
        "cache_rel": f"plugins/cache/{mkt_name}/{plugin_name}/{version}",
        **metrics,
    }


def _stage_codex_plugins(
    *,
    codex_stage_dir: Path,
    codex_plugin_dirs: Sequence[Path | str] | None,
    codex_marketplace_plugins: Sequence[str] | None,
) -> tuple[dict[str, str], list[str], list[dict[str, Any]]]:
    """Stage local Codex plugin directories and pinned external marketplaces into codex_stage_dir."""
    mkt_registry: dict[str, dict[str, Any]] = {}
    seen_selectors: set[str] = set()
    enabled_plugins: list[str] = []
    manifest_entries: list[dict[str, Any]] = []

    for raw_dir in codex_plugin_dirs or ():
        pdir = Path(os.path.expanduser(str(raw_dir)))
        if pdir.is_symlink() or not pdir.is_dir():
            raise ValueError(f"Invalid or symlinked codex_plugin_dir: {raw_dir}")
        pdir_res = pdir.resolve()
        parent_hit = _detect_parent_marketplace(pdir_res)
        if parent_hit is not None:
            mkt_name, fallback_name = parent_hit
        else:
            mkt_name, fallback_name = "local-bench", pdir_res.name
        plugin_name, version = _read_codex_plugin_meta(pdir_res, fallback_name)
        entry = _stage_one_codex_plugin_into(
            src_plugin_dir=pdir_res,
            codex_stage_dir=codex_stage_dir,
            mkt_name=mkt_name,
            plugin_name=plugin_name,
            version=version,
            mkt_registry=mkt_registry,
            seen_selectors=seen_selectors,
            source_desc=str(pdir_res),
            resolved_sha="",
        )
        enabled_plugins.append(entry["selector"])
        manifest_entries.append(entry)

    for raw_spec in codex_marketplace_plugins or ():
        source, ref, req_plugin = _parse_marketplace_spec(raw_spec)
        with tempfile.TemporaryDirectory(prefix="pstack-mkt-checkout-") as tmp_co:
            checkout = Path(tmp_co) / "repo"
            resolved_source, resolved_sha = _materialize_marketplace_source(source, ref, checkout)
            checkout_res = checkout.resolve()
            mkt_json = checkout / ".agents" / "plugins" / "marketplace.json"

            if mkt_json.is_file() and not mkt_json.is_symlink():
                mkt_data = json.loads(mkt_json.read_text(encoding="utf-8"))
                mkt_name = str(mkt_data.get("name") or Path(source).name).strip() or "external"
                raw_plugins = mkt_data.get("plugins") or []
                if not isinstance(raw_plugins, list) or not raw_plugins:
                    raise ValueError(f"Marketplace {resolved_source} declares no plugins")
                selected: list[tuple[str, Path]] = []
                for item in raw_plugins:
                    if not isinstance(item, dict):
                        continue
                    pname = str(item.get("name") or "").strip()
                    if req_plugin is not None and pname != req_plugin:
                        continue
                    src_obj = item.get("source")
                    rel_path = src_obj.get("path") if isinstance(src_obj, dict) else None
                    if not isinstance(rel_path, str) or not rel_path.strip():
                        raise ValueError(f"Marketplace plugin {pname!r} missing local source.path")
                    plug_cand = (checkout / rel_path).resolve()
                    if plug_cand != checkout_res and not plug_cand.is_relative_to(checkout_res):
                        raise ValueError(f"Marketplace plugin path escapes repo root: {rel_path!r}")
                    if plug_cand.is_symlink() or not plug_cand.is_dir():
                        raise FileNotFoundError(f"Marketplace plugin path missing: {rel_path!r}")
                    selected.append((pname or plug_cand.name, plug_cand))
                if not selected:
                    raise ValueError(
                        f"Requested plugin {req_plugin!r} not found in marketplace {resolved_source}"
                    )
                for pname, plug_path in selected:
                    meta_name, version = _read_codex_plugin_meta(plug_path, pname)
                    entry = _stage_one_codex_plugin_into(
                        src_plugin_dir=plug_path,
                        codex_stage_dir=codex_stage_dir,
                        mkt_name=mkt_name,
                        plugin_name=meta_name,
                        version=version,
                        mkt_registry=mkt_registry,
                        seen_selectors=seen_selectors,
                        source_desc=resolved_source,
                        resolved_sha=resolved_sha,
                    )
                    enabled_plugins.append(entry["selector"])
                    manifest_entries.append(entry)
            elif (checkout / ".codex-plugin" / "plugin.json").is_file():
                plug_name, version = _read_codex_plugin_meta(
                    checkout, req_plugin or Path(source).name or "plugin"
                )
                mkt_name = req_plugin or plug_name
                entry = _stage_one_codex_plugin_into(
                    src_plugin_dir=checkout,
                    codex_stage_dir=codex_stage_dir,
                    mkt_name=mkt_name,
                    plugin_name=plug_name,
                    version=version,
                    mkt_registry=mkt_registry,
                    seen_selectors=seen_selectors,
                    source_desc=resolved_source,
                    resolved_sha=resolved_sha,
                )
                enabled_plugins.append(entry["selector"])
                manifest_entries.append(entry)
            elif (checkout / "skills").is_dir():
                plug_name = req_plugin or Path(source).name or "external-skills"
                mkt_name = plug_name
                entry = _stage_one_codex_plugin_into(
                    src_plugin_dir=checkout,
                    codex_stage_dir=codex_stage_dir,
                    mkt_name=mkt_name,
                    plugin_name=plug_name,
                    version="local",
                    mkt_registry=mkt_registry,
                    seen_selectors=seen_selectors,
                    source_desc=resolved_source,
                    resolved_sha=resolved_sha,
                )
                enabled_plugins.append(entry["selector"])
                manifest_entries.append(entry)
            else:
                raise FileNotFoundError(
                    f"Marketplace repo {resolved_source} lacks .agents/plugins/marketplace.json, "
                    ".codex-plugin/plugin.json, and skills/"
                )

    container_marketplaces: dict[str, str] = {}
    for mkt_name, payload in mkt_registry.items():
        mkt_meta_dir = codex_stage_dir / "plugins" / "marketplaces" / mkt_name / ".agents" / "plugins"
        mkt_meta_dir.mkdir(parents=True, exist_ok=True)
        (mkt_meta_dir / "marketplace.json").write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        container_marketplaces[mkt_name] = f"/bench-home/.codex/plugins/marketplaces/{mkt_name}"

    return container_marketplaces, enabled_plugins, manifest_entries


def _stage_agy_plugins(
    *,
    plugins_stage_root: Path,
    agy_plugin_dirs: Sequence[Path | str] | None,
    git_ref: str | None,
    repo_root: Path,
    validate: bool,
    agy_bin: Path | None,
    dry_run: bool,
) -> list[dict[str, Any]]:
    """Stage Antigravity plugin directories cleanly without invoking agy-pstack build scripts."""
    entries: list[dict[str, Any]] = []
    source_dirs: list[tuple[Path, str]] = []

    for raw in agy_plugin_dirs or ():
        p = Path(os.path.expanduser(str(raw)))
        if p.is_symlink() or not p.is_dir():
            raise ValueError(f"Invalid or symlinked agy_plugin_dir: {raw}")
        source_dirs.append((p.resolve(), ""))

    temp_extract: Path | None = None
    try:
        if not source_dirs and git_ref:
            temp_extract = Path(tempfile.mkdtemp(prefix="pstack-agy-ref-"))
            resolved_sha = _extract_git_tree_archive(repo_root, git_ref, temp_extract)
            plug_root = temp_extract / "plugins"
            if plug_root.is_dir():
                for child in sorted(plug_root.iterdir()):
                    if child.is_dir() and not child.is_symlink() and (child / "plugin.json").is_file():
                        source_dirs.append((child, resolved_sha))

        seen_names: set[str] = set()
        for src_dir, sha in source_dirs:
            manifest_file = src_dir / "plugin.json"
            if manifest_file.is_symlink() or not manifest_file.is_file():
                raise FileNotFoundError(f"Antigravity plugin missing plugin.json: {src_dir}")
            manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
            plug_name = str(manifest_data.get("name") or src_dir.name).strip()
            if not plug_name or "/" in plug_name or ".." in plug_name:
                raise ValueError(f"Invalid Antigravity plugin name {plug_name!r} in {src_dir}")
            if plug_name in seen_names:
                raise ValueError(f"Duplicate Antigravity plugin name staged: {plug_name!r}")
            seen_names.add(plug_name)

            dst_dir = plugins_stage_root / plug_name
            copy_tree_nofollow(src_dir, dst_dir)
            if validate and not dry_run and agy_bin is not None:
                proc = subprocess.run(
                    [str(agy_bin), "plugin", "validate", str(dst_dir), "--strict", "--json"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"agy plugin validate failed for {plug_name}: {(proc.stderr or proc.stdout).strip()}"
                    )
            metrics = measure_plugin_tree(dst_dir)
            entries.append(
                {
                    "plugin": plug_name,
                    "source": str(src_dir),
                    "resolved_sha": sha,
                    "install_rel": f".gemini/config/plugins/{plug_name}",
                    **metrics,
                }
            )
    finally:
        if temp_extract is not None:
            shutil.rmtree(temp_extract, ignore_errors=True)
    return entries


def check_codex_auth_in_docker(
    *,
    image: str = DEFAULT_IMAGE,
    codex_bin: Path | None = None,
    host_codex_dir: Path | None = None,
    codex_account: str | None = None,
    model: str = DEFAULT_CODEX_MODEL,
    timeout_s: int = 90,
) -> dict[str, Any]:
    """Verify staged Codex credentials work live inside a disposable Docker container (never mutates host)."""
    resolved_codex = _resolve_codex_binary(codex_bin)
    resolved_dir, source = resolve_host_codex_dir(
        explicit_dir=host_codex_dir,
        codex_account=codex_account,
    )
    if resolved_codex is None:
        return {
            "codex_authenticated": False,
            "codex_source": source,
            "codex_error": "codex CLI binary not found on host",
        }
    stage_root = Path(tempfile.mkdtemp(prefix="pstack-codex-check-"))
    try:
        codex_stage = stage_root / ".codex"
        if not _stage_codex_auth_file(resolved_dir, codex_stage):
            return {
                "codex_authenticated": False,
                "codex_source": source,
                "codex_error": f"missing auth.json in resolved Codex dir ({source})",
            }
        (codex_stage / "config.toml").write_text(
            build_container_codex_config(
                auth_mode="oauth-volume",
                model=model,
                reasoning_effort="low",
            ),
            encoding="utf-8",
        )
        os.chmod(codex_stage / "config.toml", 0o600)

        uid, gid = os.getuid(), os.getgid()
        cmd = [
            "docker",
            "run",
            "--rm",
            "--init",
            "--user",
            f"{uid}:{gid}",
            "-e",
            "HOME=/bench-home",
            "-e",
            "CODEX_HOME=/bench-home/.codex",
            "-v",
            f"{stage_root}:/bench-stage:ro",
            *_codex_binary_mounts(resolved_codex),
            image,
            (
                "mkdir -p -m 0700 /bench-home/.codex && "
                "cp -a /bench-stage/.codex/. /bench-home/.codex/ && "
                f"codex exec --skip-git-repo-check -C /tmp -s read-only -m {shlex.quote(model)} "
                '-c model_reasoning_effort="low" -o /tmp/codex-preflight.txt '
                '"Reply with only OK"'
            ),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
        except subprocess.TimeoutExpired:
            return {
                "codex_authenticated": False,
                "codex_source": source,
                "codex_error": f"codex preflight timed out after {timeout_s}s",
            }
        combined = f"{proc.stdout}\n{proc.stderr}"
        has_auth_err = "401 Unauthorized" in combined or "token_expired" in combined
        ok = proc.returncode == 0 and not has_auth_err
        err_msg = ""
        if not ok:
            raw_err = (proc.stderr or proc.stdout).strip()
            err_msg = raw_err[-300:] if raw_err else f"exit code {proc.returncode}"
        return {
            "codex_authenticated": ok,
            "codex_source": source,
            "codex_error": err_msg,
        }
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def build_image(image: str = DEFAULT_IMAGE, dockerfile_dir: Path = DOCKERFILE_DIR) -> None:
    subprocess.run(["docker", "build", "-t", image, str(dockerfile_dir)], check=True)


def auth_init(
    *,
    image: str = DEFAULT_IMAGE,
    auth_volume: str = DEFAULT_AUTH_VOLUME,
    agy_bin: Path | None = None,
) -> int:
    """Launch a one-time interactive SSH-OAuth sign-in inside a persistent Docker volume."""
    resolved_agy = _resolve_binary(agy_bin, "agy", [Path.home() / ".local" / "bin" / "agy"])
    uid, gid = os.getuid(), os.getgid()
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{auth_volume}:/bench-home",
            image,
            f"chown -R {uid}:{gid} /bench-home",
        ],
        check=True,
    )
    cmd = [
        "docker",
        "run",
        "-it",
        "--rm",
        "--user",
        f"{uid}:{gid}",
        "-e",
        "HOME=/bench-home",
        "-e",
        "SSH_CONNECTION=1 1 1 1",
        "-v",
        f"{auth_volume}:/bench-home",
        "-v",
        f"{resolved_agy}:/usr/local/bin/agy:ro",
        image,
        "agy",
    ]
    proc = subprocess.run(cmd)
    return proc.returncode


def auth_status(
    *,
    image: str = DEFAULT_IMAGE,
    auth_volume: str = DEFAULT_AUTH_VOLUME,
    agy_bin: Path | None = None,
    codex_bin: Path | None = None,
    host_codex_dir: Path | None = None,
    codex_account: str | None = None,
    check_codex: bool = True,
) -> dict[str, Any]:
    """Verify whether the persistent Docker auth volume and host Codex auth are signed in."""
    resolved_agy = _resolve_binary(agy_bin, "agy", [Path.home() / ".local" / "bin" / "agy"])
    uid, gid = os.getuid(), os.getgid()
    cmd = [
        "docker",
        "run",
        "--rm",
        "--user",
        f"{uid}:{gid}",
        "-e",
        "HOME=/bench-home",
        "-v",
        f"{auth_volume}:/bench-home:ro",
        "-v",
        f"{resolved_agy}:/usr/local/bin/agy:ro",
        image,
        "cp -a /bench-home /tmp/check-home && HOME=/tmp/check-home agy models",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    models = [ln.split("\t", 1)[0].strip() for ln in proc.stdout.splitlines() if "\t" in ln]
    out: dict[str, Any] = {
        "authenticated": proc.returncode == 0 and len(models) > 0,
        "auth_volume": auth_volume,
        "model_count": len(models),
        "sample_models": models[:8],
        "stderr": proc.stderr.strip()[:300] if proc.returncode != 0 else "",
    }
    if check_codex:
        out.update(
            check_codex_auth_in_docker(
                image=image,
                codex_bin=codex_bin,
                host_codex_dir=host_codex_dir,
                codex_account=codex_account,
            )
        )
    return out


def run_docker_arm(
    *,
    runner: str = "codex",
    task_dir: Path,
    arm_label: str,
    run_id: str,
    out_dir: Path,
    title: str,
    model: str | None = None,
    reasoning_effort: str = "xhigh",
    git_ref: str | None = None,
    codex_plugin_dirs: Sequence[Path | str] | None = None,
    codex_marketplace_plugins: Sequence[str] | None = None,
    agy_plugin_dirs: Sequence[Path | str] | None = None,
    tasks_dir: Path | None = None,
    image: str = DEFAULT_IMAGE,
    auth_mode: str = "oauth-volume",
    auth_volume: str = DEFAULT_AUTH_VOLUME,
    env_file: Path | None = None,
    models_profile: str = "zero-claude",
    models_file: Path | None = None,
    memory_dir: Path | None = None,
    container_run_slot: int = 1,
    timeout_s: int = 10800,
    score: bool = False,
    repo_root: Path = REPO_ROOT,
    agy_bin: Path | None = None,
    codex_bin: Path | None = None,
    host_codex_dir: Path | None = None,
    codex_account: str | None = None,
    codex_account_bin: Path | None = None,
    require_codex_auth: bool = False,
    codex_sandbox: str = "workspace-write",
    codex_auto_orchestration: bool = False,
    codex_max_threads: int | None = None,
    codex_agents_md: str | None = None,
    codex_agents_md_file: Path | None = None,
    strip_prompt_slash_prefix: bool = False,
    prompt_prefix: str = "",
    container_umask: str | int | None = None,
    validate_plugin: bool = True,
    dry_run: bool = False,
    allow_labeled_title: bool = False,
) -> dict[str, Any]:
    """Run one isolated benchmark arm (Codex or Antigravity) inside a disposable Docker container."""
    runner_norm = str(runner).strip().lower()
    if runner_norm not in ("codex", "agy"):
        raise ValueError(f"Unsupported runner {runner!r}; expected 'codex' or 'agy'")

    repo_root = repo_root.resolve()
    resolved_task_dir = resolve_task_dir(task_dir, tasks_dir=tasks_dir, repo_root=repo_root)
    out_dir = Path(os.path.abspath(os.path.expanduser(str(out_dir))))

    if not allow_labeled_title:
        title_hits = lint_arm_blind_label(title)
        if title_hits:
            raise ValueError(
                f"Title leaks arm identity ({title_hits}): {title!r}. Use an arm-blind title."
            )
    if auth_mode not in ("oauth-volume", "api-key"):
        raise ValueError(f"Unsupported auth_mode {auth_mode!r}; expected oauth-volume or api-key")
    if codex_sandbox not in ("workspace-write", "danger-full-access"):
        raise ValueError(
            f"Unsupported codex_sandbox {codex_sandbox!r}; expected 'workspace-write' or 'danger-full-access'"
        )
    if codex_agents_md is not None and codex_agents_md_file is not None:
        raise ValueError("Pass at most one of codex_agents_md and codex_agents_md_file")
    if codex_auto_orchestration and (codex_agents_md is not None or codex_agents_md_file is not None):
        raise ValueError("Cannot combine codex_auto_orchestration with explicit codex_agents_md/codex_agents_md_file")
    effective_codex_max_threads: int | None = codex_max_threads
    if codex_auto_orchestration and effective_codex_max_threads is None:
        effective_codex_max_threads = DEFAULT_CODEX_MAX_THREADS
    if codex_auto_orchestration and effective_codex_max_threads is not None:
        validate_codex_max_threads(effective_codex_max_threads)
    elif effective_codex_max_threads is not None:
        if (
            isinstance(effective_codex_max_threads, bool)
            or not isinstance(effective_codex_max_threads, int)
            or not (1 <= effective_codex_max_threads <= 128)
        ):
            raise ValueError(
                f"Unsupported codex_max_threads {effective_codex_max_threads!r} (expected int in 1..128)"
            )

    staged_codex_agents_text: str | None = None
    if runner_norm == "codex":
        if codex_auto_orchestration:
            assert effective_codex_max_threads is not None
            staged_codex_agents_text = render_codex_auto_block(max_threads=effective_codex_max_threads) + "\n"
        elif codex_agents_md is not None:
            staged_codex_agents_text = codex_agents_md
        elif codex_agents_md_file is not None:
            raw_af = Path(os.path.expanduser(str(codex_agents_md_file)))
            if raw_af.is_symlink() or not raw_af.is_file():
                raise ValueError(f"Invalid or symlinked codex_agents_md_file: {codex_agents_md_file}")
            staged_codex_agents_text = raw_af.read_text(encoding="utf-8")
    resolved_umask = resolve_container_umask(container_umask)
    resolved_model = model or (DEFAULT_CODEX_MODEL if runner_norm == "codex" else DEFAULT_AGY_MODEL)

    init_script = resolved_task_dir / "init_repo.py"
    if not init_script.is_file():
        raise FileNotFoundError(f"Missing task init_repo.py: {init_script}")
    task_meta = json.loads((resolved_task_dir / "task.json").read_text(encoding="utf-8"))
    task_id = str(task_meta.get("task_id") or resolved_task_dir.name)

    container_repo = f"/bench/run-{container_run_slot}"
    prompt = render_task_prompt(resolved_task_dir, Path(container_repo))
    if strip_prompt_slash_prefix:
        prompt = re.sub(r"^\s*/[A-Za-z0-9._:-]+\s+", "", prompt, count=1)
    if prompt_prefix:
        prompt = f"{prompt_prefix}{prompt}"

    resolved_memory_dir: str | None = None
    if memory_dir is not None:
        raw_mem = Path(os.path.expanduser(str(memory_dir)))
        if raw_mem.is_symlink() or not raw_mem.is_dir():
            raise ValueError(f"Invalid or symlinked --memory-dir: {memory_dir}")
        resolved_memory_dir = str(raw_mem.resolve())
        prompt = (
            f"{prompt.rstrip()}\n\n"
            f"Optional reference notes are available in `/bench/memory` "
            f"(read only relevant files on demand; do not copy them into `{container_repo}`).\n"
        )
        violations = lint_prompt(prompt)
        if violations:
            raise ValueError(f"Prompt with memory pointer failed lint: {violations}")

    resolved_agy = _resolve_binary(
        agy_bin,
        "agy",
        [Path.home() / ".local" / "bin" / "agy"],
        required=(runner_norm == "agy" or agy_bin is not None),
    )
    resolved_codex = _resolve_codex_binary(codex_bin)
    if runner_norm == "codex" and resolved_codex is None:
        raise FileNotFoundError("Could not locate real 'codex' CLI binary on host")

    if auth_mode == "oauth-volume":
        resolved_codex_dir, codex_source = resolve_codex_home(
            explicit_dir=host_codex_dir,
            codex_account=codex_account,
            codex_account_bin=codex_account_bin,
            require_auth=True,
        )
        if runner_norm == "codex" and not dry_run and not _has_codex_auth_file(resolved_codex_dir):
            raise RuntimeError(
                f"Missing host Codex auth.json ({codex_source}: {resolved_codex_dir}) for --runner codex "
                "(--auth-mode oauth-volume). Pass --codex-dir / --codex-account or use --auth-mode api-key."
            )
        if require_codex_auth and not dry_run:
            codex_check = check_codex_auth_in_docker(
                image=image,
                codex_bin=resolved_codex,
                host_codex_dir=resolved_codex_dir,
                codex_account=None,
                model=resolved_model if runner_norm == "codex" else DEFAULT_CODEX_MODEL,
            )
            if not codex_check["codex_authenticated"]:
                raise RuntimeError(
                    f"Codex preflight failed ({codex_check['codex_source']}): {codex_check['codex_error']}"
                )
    else:
        resolved_codex_dir, codex_source = None, "api-key"

    out_dir.mkdir(parents=True, exist_ok=True)
    host_repo_dir = out_dir / "repo"
    if host_repo_dir.exists():
        shutil.rmtree(host_repo_dir)
    init_proc = subprocess.run(
        [sys.executable, str(init_script), "--dest", str(host_repo_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    base_sha = json.loads(init_proc.stdout)["base_sha"]
    if (host_repo_dir / "holdout").exists():
        raise RuntimeError(f"Contamination guard: holdout/ found inside materialized repo {host_repo_dir}")

    stage_root = Path(tempfile.mkdtemp(prefix="pstack-docker-stage-"))
    container_home = Path(tempfile.mkdtemp(prefix="pstack-docker-home-"))
    manifest_path = out_dir / "arm-manifest.json"
    app_data_brain = out_dir / "app_data" / "brain"
    codex_sessions_out = out_dir / "codex_sessions"
    staged_codex_out: Path | None = None

    try:
        # Stage Antigravity plugins/rules/settings (used by runner='agy' AND read-only agy -p in runner='codex').
        agy_plugins_stage = stage_root / ".gemini" / "config" / "plugins"
        agy_plugins_stage.mkdir(parents=True, exist_ok=True)
        agy_manifest_entries = _stage_agy_plugins(
            plugins_stage_root=agy_plugins_stage,
            agy_plugin_dirs=agy_plugin_dirs,
            git_ref=git_ref if runner_norm == "agy" else None,
            repo_root=repo_root,
            validate=validate_plugin,
            agy_bin=resolved_agy,
            dry_run=dry_run,
        )

        rules_dir = stage_root / ".gemini" / "config" / "rules"
        rules_dir.mkdir(parents=True, exist_ok=True)
        if models_file is not None:
            models_text = Path(models_file).expanduser().read_text(encoding="utf-8")
        else:
            models_text = render_pstack_models(models_profile)
        (rules_dir / "pstack-models.md").write_text(models_text, encoding="utf-8")

        cli_dir = stage_root / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True, exist_ok=True)
        settings = build_container_settings(auth_mode=auth_mode, container_repo=container_repo)
        (cli_dir / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

        prompt_host = stage_root / "prompt.md"
        prompt_host.write_text(prompt, encoding="utf-8")

        # Stage isolated Codex config.toml + plugins/marketplaces + optional auth.json.
        codex_stage_dir = stage_root / ".codex"
        codex_stage_dir.mkdir(parents=True, exist_ok=True)
        codex_marketplaces, enabled_codex_plugins, codex_manifest_entries = _stage_codex_plugins(
            codex_stage_dir=codex_stage_dir,
            codex_plugin_dirs=codex_plugin_dirs if runner_norm == "codex" else None,
            codex_marketplace_plugins=codex_marketplace_plugins if runner_norm == "codex" else None,
        )
        codex_cfg_text = build_container_codex_config(
            auth_mode=auth_mode,
            model=resolved_model if runner_norm == "codex" else DEFAULT_CODEX_MODEL,
            reasoning_effort=reasoning_effort,
            sandbox_mode=codex_sandbox,
            container_repo=container_repo,
            marketplaces=codex_marketplaces,
            enabled_plugins=enabled_codex_plugins,
            max_threads=effective_codex_max_threads if runner_norm == "codex" else None,
        )
        cfg_dst = codex_stage_dir / "config.toml"
        cfg_dst.write_text(codex_cfg_text, encoding="utf-8")
        os.chmod(cfg_dst, 0o600)

        codex_agents_md_bytes = 0
        if staged_codex_agents_text is not None:
            agents_dst = codex_stage_dir / "AGENTS.md"
            agents_dst.write_text(staged_codex_agents_text, encoding="utf-8")
            os.chmod(agents_dst, 0o600)
            codex_agents_md_bytes = len(staged_codex_agents_text.encode("utf-8"))

        # Persist credential-free staged Codex tree for auditability before adding auth.json to stage_root.
        if runner_norm == "codex":
            staged_codex_out = out_dir / "staged_codex"
            if staged_codex_out.exists():
                shutil.rmtree(staged_codex_out)
            copy_tree_nofollow(codex_stage_dir, staged_codex_out)

        if auth_mode == "oauth-volume":
            staged_codex_auth = _stage_codex_auth_file(resolved_codex_dir, codex_stage_dir)
            if runner_norm == "codex" and not dry_run and not staged_codex_auth:
                raise RuntimeError(
                    f"Missing host Codex auth.json ({codex_source}: {resolved_codex_dir}) for --runner codex."
                )

        resolved_arm_sha = next(
            (
                str(entry.get("resolved_sha") or "").strip()
                for entries in (agy_manifest_entries, codex_manifest_entries)
                for entry in entries
                if entry.get("resolved_sha")
            ),
            "",
        )
        plugin_rule_bytes = sum(
            int(entry.get("always_on_rule_bytes") or 0)
            for entries in (agy_manifest_entries, codex_manifest_entries)
            for entry in entries
        )
        arm_manifest = {
            "schema_version": 1,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "runner": runner_norm,
            "arm": arm_label,
            "git_ref": git_ref or "",
            "git_sha": resolved_arm_sha,
            "always_on_rule_bytes": plugin_rule_bytes + codex_agents_md_bytes,
            "codex_agents_md_bytes": codex_agents_md_bytes,
            "codex_auto_orchestration": bool(codex_auto_orchestration and runner_norm == "codex"),
            "codex_max_threads": effective_codex_max_threads if runner_norm == "codex" else None,
            "codex_plugins": codex_manifest_entries,
            "agy_plugins": agy_manifest_entries,
        }
        manifest_path.write_text(json.dumps(arm_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        uid, gid = os.getuid(), os.getgid()
        safe_slug = _SAFE_SLUG_RE.sub("-", f"{task_id}-{run_id}").strip("-")[:44]
        container_name = f"pstack-bench-{safe_slug}-s{container_run_slot}-{os.getpid()}"
        docker_cmd: list[str] = [
            "docker",
            "run",
            "--rm",
            "--init",
            "--name",
            container_name,
            "--user",
            f"{uid}:{gid}",
            "-e",
            "HOME=/bench-home",
            "-e",
            "CODEX_HOME=/bench-home/.codex",
            "-e",
            "PATH=/usr/local/bin:/usr/local/cargo/bin:/usr/bin:/bin",
            "-e",
            "CARGO_TARGET_DIR=/tmp/cargo-target",
            "-v",
            f"{container_home}:/bench-home",
            "-v",
            f"{stage_root}:/bench-stage:ro",
            "-v",
            f"{host_repo_dir}:{container_repo}",
        ]
        if resolved_agy is not None:
            docker_cmd.extend(["-v", f"{resolved_agy}:/usr/local/bin/agy:ro"])
        if resolved_codex is not None:
            docker_cmd.extend(_codex_binary_mounts(resolved_codex))
        if resolved_memory_dir is not None:
            docker_cmd.extend(["-v", f"{resolved_memory_dir}:/bench/memory:ro"])

        host_cargo = Path.home() / ".cargo"
        host_rustup = Path.home() / ".rustup"
        if host_cargo.is_dir() and host_rustup.is_dir():
            docker_cmd.extend(
                [
                    "-v",
                    f"{host_cargo}:/usr/local/cargo:ro",
                    "-v",
                    f"{host_rustup}:/usr/local/rustup:ro",
                    "-e",
                    "CARGO_HOME=/usr/local/cargo",
                    "-e",
                    "RUSTUP_HOME=/usr/local/rustup",
                ]
            )

        mount_auth_src = auth_mode == "oauth-volume" and (
            runner_norm == "agy" or resolved_agy is not None
        )
        if mount_auth_src:
            docker_cmd.extend(["-v", f"{auth_volume}:/auth-src:ro"])
        elif auth_mode == "api-key":
            if env_file is not None:
                docker_cmd.extend(["--env-file", str(env_file.expanduser().resolve())])
            else:
                for key in ("GEMINI_API_KEY", "OPENAI_API_KEY"):
                    if os.environ.get(key):
                        docker_cmd.extend(["-e", key])

        pre_steps: list[str] = []
        if mount_auth_src:
            pre_steps.append(
                "cp -a /auth-src/. /bench-home/ 2>/dev/null || true; "
                "rm -rf /bench-home/.gemini/antigravity-cli/brain /bench-home/.gemini/antigravity-cli/conversations "
                "/bench-home/.gemini/antigravity-cli/log /bench-home/.gemini/config/plugins /bench-home/.gemini/config/rules"
            )
        pre_steps.append(
            "mkdir -p /bench-home/.gemini/config/plugins /bench-home/.gemini/config/rules /bench-home/.gemini/antigravity-cli && "
            "{ cp -a /bench-stage/.gemini/config/plugins/. /bench-home/.gemini/config/plugins/ 2>/dev/null || true; } && "
            "cp -a /bench-stage/.gemini/config/rules/pstack-models.md /bench-home/.gemini/config/rules/pstack-models.md && "
            "cp -a /bench-stage/.gemini/antigravity-cli/settings.json /bench-home/.gemini/antigravity-cli/settings.json && "
            "(if [ -d /bench-stage/.codex ]; then mkdir -p -m 0700 /bench-home/.codex && cp -a /bench-stage/.codex/. /bench-home/.codex/; fi)"
        )

        if runner_norm == "codex":
            effort_arg = (
                f"-c {shlex.quote(f'model_reasoning_effort={json.dumps(reasoning_effort)}')} "
                if reasoning_effort
                else ""
            )
            exec_cmd = (
                f"codex exec --json -C {shlex.quote(container_repo)} -s {shlex.quote(codex_sandbox)} "
                f"-m {shlex.quote(resolved_model)} {effort_arg}"
                f'-o /bench-home/codex_last_message.md "$(cat /bench-stage/prompt.md)" < /dev/null'
            )
        else:
            exec_cmd = (
                f"agy --model {shlex.quote(resolved_model)} --output-format stream-json "
                f"--print-timeout {int(timeout_s)}s "
                f'-p "$(cat /bench-stage/prompt.md)"'
            )

        scrub_cmd = (
            "rc=$?; "
            "rm -rf /bench-home/.codex/auth.json /bench-home/.gemini/oauth* "
            "/bench-home/.gemini/google_accounts.json /bench-home/.gemini/antigravity-cli/auth* 2>/dev/null || true; "
            "exit $rc"
        )
        inner_shell = (
            " && ".join(pre_steps)
            + f" && umask {resolved_umask} && cd {shlex.quote(container_repo)} && "
            + f"{exec_cmd}; {scrub_cmd}"
        )
        docker_cmd.extend([image, inner_shell])

        stream_path = out_dir / "stream.jsonl"
        stderr_path = out_dir / "container.stderr.log"
        stream_summary: dict[str, Any] = {
            "conversation_id": "",
            "status": "DRY_RUN" if dry_run else "UNKNOWN",
            "duration_seconds": None,
            "num_turns": None,
            "usage": {},
            "error": "",
        }
        exit_code = 0

        if not dry_run:
            timed_out = False
            with open(stream_path, "w", encoding="utf-8") as fout, open(stderr_path, "w", encoding="utf-8") as ferr:
                try:
                    proc = subprocess.run(
                        docker_cmd,
                        stdout=fout,
                        stderr=ferr,
                        timeout=timeout_s + 120,
                        check=False,
                    )
                    exit_code = proc.returncode
                except subprocess.TimeoutExpired:
                    timed_out = True
                    exit_code = 124
                    subprocess.run(
                        ["docker", "rm", "-f", container_name],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
            stream_raw = stream_path.read_text(encoding="utf-8", errors="replace")
            if runner_norm == "codex":
                stream_summary = parse_codex_stream_json(stream_raw, exit_code=exit_code)
            else:
                stream_summary = parse_stream_json(stream_raw)
            if timed_out:
                stream_summary["status"] = "TIMEOUT"

            if runner_norm == "codex":
                src_sessions = container_home / ".codex" / "sessions"
                if codex_sessions_out.exists():
                    shutil.rmtree(codex_sessions_out)
                codex_sessions_out.mkdir(parents=True, exist_ok=True)
                if src_sessions.is_dir() and not src_sessions.is_symlink():
                    copy_tree_nofollow(src_sessions, codex_sessions_out, on_symlink="skip")
                last_msg = container_home / "codex_last_message.md"
                if last_msg.is_file() and not last_msg.is_symlink():
                    shutil.copy2(last_msg, out_dir / "codex_last_message.md")

            src_brain = container_home / ".gemini" / "antigravity-cli" / "brain"
            if app_data_brain.exists():
                shutil.rmtree(app_data_brain)
            if runner_norm == "agy":
                app_data_brain.mkdir(parents=True, exist_ok=True)
            if src_brain.is_dir() and not src_brain.is_symlink():
                if runner_norm == "agy" or any(src_brain.iterdir()):
                    app_data_brain.parent.mkdir(parents=True, exist_ok=True)
                    copy_tree_nofollow(src_brain, app_data_brain, on_symlink="skip")

        meta: dict[str, Any] = {
            "schema_version": 1,
            "runner": runner_norm,
            "execution_backend": "docker",
            "docker_image": image,
            "auth_mode": auth_mode,
            "codex_source": codex_source,
            "container_umask": resolved_umask,
            "models_profile": models_profile,
            "task": task_id,
            "task_id": task_id,
            "task_dir": str(resolved_task_dir),
            "arm": arm_label,
            "run_id": run_id,
            "git_ref": git_ref or "",
            "git_sha": arm_manifest["git_sha"],
            "repo": str(host_repo_dir),
            "container_repo": container_repo,
            "base_sha": base_sha,
            "conversation_id": stream_summary["conversation_id"],
            "offline_brain_dir": str(app_data_brain) if (runner_norm == "agy" or app_data_brain.is_dir()) else "",
            "codex_sessions_dir": str(codex_sessions_out) if codex_sessions_out.is_dir() else "",
            "staged_codex_dir": str(staged_codex_out) if staged_codex_out is not None else "",
            "title": title,
            "model": resolved_model,
            "arm_manifest": str(manifest_path),
            "memory_dir": resolved_memory_dir,
            "dry_run": dry_run,
            "docker_exit_code": exit_code,
            "stream_status": stream_summary["status"],
            "duration_seconds": stream_summary["duration_seconds"],
            "launched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "docker_cmd": docker_cmd,
        }
        (out_dir / "launch.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        if score and not dry_run:
            score_run(
                arm=arm_label,
                run_id=run_id,
                repo_path=host_repo_dir,
                base_ref=base_sha,
                out_dir=out_dir,
                task_dir=resolved_task_dir,
                conversation_id=stream_summary["conversation_id"] or None,
                codex_home_dir=codex_sessions_out if runner_norm == "codex" else None,
                offline_brain_dir=app_data_brain if runner_norm == "agy" else None,
                arm_manifest_path=manifest_path,
                offline=True,
            )
        return meta
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)
        shutil.rmtree(container_home, ignore_errors=True)
        scrub_credentials(out_dir)


def run_suite(
    spec_path: Path,
    *,
    concurrency: int = 2,
    repo_root: Path = REPO_ROOT,
    tasks_dir: Path | None = None,
    codex_account: str | None = None,
    host_codex_dir: Path | None = None,
    require_codex_auth: bool = True,
    container_umask: str | int | None = None,
) -> list[dict[str, Any]]:
    """Run multiple independent Docker benchmark arms in parallel."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    arms = spec.get("arms")
    if not isinstance(arms, list) or not arms:
        raise ValueError(f"Suite spec {spec_path} must contain a non-empty 'arms' list")
    defaults = spec.get("defaults") or {}
    suite_tasks_dir = tasks_dir or (Path(spec["tasks_dir"]) if spec.get("tasks_dir") else None)
    results: list[dict[str, Any]] = []

    if require_codex_auth:
        checked_keys: set[tuple[str, str | None, str | None]] = set()
        for item in arms:
            merged = {**defaults, **item}
            if bool(merged.get("dry_run", False)):
                continue
            if merged.get("auth_mode", "oauth-volume") != "oauth-volume":
                continue
            arm_runner = str(merged.get("runner", "codex")).strip().lower()
            needs_codex = arm_runner == "codex"
            if not needs_codex:
                profile = str(merged.get("models_profile", "zero-claude"))
                models_txt = (
                    Path(merged["models_file"]).expanduser().read_text(encoding="utf-8")
                    if merged.get("models_file")
                    else render_pstack_models(profile)
                )
                needs_codex = "codex:" in models_txt
            if not needs_codex:
                continue
            arm_img = str(merged.get("image", DEFAULT_IMAGE))
            arm_acct = codex_account or merged.get("codex_account")
            arm_cdir_raw = host_codex_dir or (Path(merged["codex_dir"]) if merged.get("codex_dir") else None)
            key = (arm_img, str(arm_acct) if arm_acct else None, str(arm_cdir_raw) if arm_cdir_raw else None)
            if key in checked_keys:
                continue
            checked_keys.add(key)
            preflight = check_codex_auth_in_docker(
                image=arm_img,
                host_codex_dir=arm_cdir_raw,
                codex_account=str(arm_acct) if arm_acct else None,
            )
            if not preflight["codex_authenticated"]:
                raise RuntimeError(
                    f"Codex auth preflight failed before launching suite ({preflight['codex_source']}): "
                    f"{preflight['codex_error']}. Refresh your codex-account profile or pass --skip-codex-preflight."
                )

    def _run_one(idx: int, item: dict[str, Any]) -> dict[str, Any]:
        merged = {**defaults, **item}
        arm_acct = codex_account or merged.get("codex_account")
        arm_cdir = host_codex_dir or (Path(merged["codex_dir"]) if merged.get("codex_dir") else None)
        raw_task = merged.get("task_dir") or merged.get("task")
        if not raw_task:
            raise ValueError(f"Arm {idx} missing required 'task_dir'")
        arm_tasks_dir = suite_tasks_dir or (Path(merged["tasks_dir"]) if merged.get("tasks_dir") else None)
        return run_docker_arm(
            runner=str(merged.get("runner", "codex")),
            task_dir=Path(raw_task),
            tasks_dir=arm_tasks_dir,
            arm_label=str(merged["arm_label"]),
            run_id=str(merged["run_id"]),
            out_dir=Path(merged["out_dir"]),
            title=str(merged.get("title") or f"Bench docker {Path(raw_task).name} — Run {idx}"),
            model=str(merged["model"]) if merged.get("model") else None,
            reasoning_effort=str(merged.get("reasoning_effort", "xhigh")),
            git_ref=str(merged["git_ref"]) if merged.get("git_ref") else None,
            codex_plugin_dirs=[Path(p) for p in merged["codex_plugin_dirs"]]
            if merged.get("codex_plugin_dirs")
            else None,
            codex_marketplace_plugins=list(merged["codex_marketplace_plugins"])
            if merged.get("codex_marketplace_plugins")
            else None,
            agy_plugin_dirs=[Path(p) for p in merged["agy_plugin_dirs"]]
            if merged.get("agy_plugin_dirs")
            else None,
            image=str(merged.get("image", DEFAULT_IMAGE)),
            auth_mode=str(merged.get("auth_mode", "oauth-volume")),
            auth_volume=str(merged.get("auth_volume", DEFAULT_AUTH_VOLUME)),
            env_file=Path(merged["env_file"]) if merged.get("env_file") else None,
            models_profile=str(merged.get("models_profile", "zero-claude")),
            models_file=Path(merged["models_file"]) if merged.get("models_file") else None,
            memory_dir=Path(merged["memory_dir"]) if merged.get("memory_dir") else None,
            container_run_slot=idx,
            timeout_s=int(merged.get("timeout_s", 10800)),
            score=bool(merged.get("score", True)),
            repo_root=repo_root,
            agy_bin=Path(merged["agy_bin"]) if merged.get("agy_bin") else None,
            codex_bin=Path(merged["codex_bin"]) if merged.get("codex_bin") else None,
            host_codex_dir=arm_cdir,
            codex_account=str(arm_acct) if arm_acct else None,
            require_codex_auth=False,
            codex_sandbox=str(merged.get("codex_sandbox", "workspace-write")),
            codex_auto_orchestration=bool(merged.get("codex_auto_orchestration", False)),
            codex_max_threads=merged.get("codex_max_threads"),
            codex_agents_md=(
                str(merged["codex_agents_md"])
                if merged.get("codex_agents_md") is not None
                else None
            ),
            codex_agents_md_file=(
                Path(merged["codex_agents_md_file"])
                if merged.get("codex_agents_md_file")
                else None
            ),
            strip_prompt_slash_prefix=bool(merged.get("strip_prompt_slash_prefix", False)),
            prompt_prefix=str(merged.get("prompt_prefix", "")),
            container_umask=container_umask if container_umask is not None else merged.get("container_umask"),
            dry_run=bool(merged.get("dry_run", False)),
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futs = [pool.submit(_run_one, idx, item) for idx, item in enumerate(arms, start=1)]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())
    results.sort(key=lambda r: r["run_id"])
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-harness Dockerized isolated benchmark runner.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="Build the benchmark Docker image.")
    p_build.add_argument("--image", default=DEFAULT_IMAGE)

    p_auth = sub.add_parser("auth-init", help="One-time interactive Antigravity OAuth login into a Docker volume.")
    p_auth.add_argument("--image", default=DEFAULT_IMAGE)
    p_auth.add_argument("--auth-volume", default=DEFAULT_AUTH_VOLUME)
    p_auth.add_argument("--agy-bin", type=Path, default=None)

    p_astat = sub.add_parser("auth-status", help="Check whether Docker Antigravity and Codex auth are signed in.")
    p_astat.add_argument("--image", default=DEFAULT_IMAGE)
    p_astat.add_argument("--auth-volume", default=DEFAULT_AUTH_VOLUME)
    p_astat.add_argument("--agy-bin", type=Path, default=None)
    p_astat.add_argument("--codex-account", default=None, help="Named codex-account profile to check.")
    p_astat.add_argument("--codex-dir", type=Path, default=None, help="Explicit host Codex config/auth dir.")
    p_astat.add_argument("--skip-codex", action="store_true", help="Skip live Codex container preflight check.")
    p_astat.add_argument("--require-codex", action="store_true", help="Exit non-zero if Codex auth preflight fails.")

    p_run = sub.add_parser("run", help="Run a single isolated benchmark arm inside Docker.")
    p_run.add_argument("--runner", choices=("codex", "agy"), default="codex")
    p_run.add_argument("--task-dir", "--task", dest="task_dir", type=Path, required=True)
    p_run.add_argument("--tasks-dir", type=Path, default=None)
    p_run.add_argument("--arm-label", required=True)
    p_run.add_argument("--run-id", required=True)
    p_run.add_argument("--ref", default=None)
    p_run.add_argument("--out-dir", type=Path, required=True)
    p_run.add_argument("--title", required=True)
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--reasoning-effort", default="xhigh")
    p_run.add_argument("--codex-plugin", action="append", dest="codex_plugin_dirs", type=Path, default=None)
    p_run.add_argument("--codex-marketplace-plugin", action="append", dest="codex_marketplace_plugins", default=None)
    p_run.add_argument("--agy-plugin", action="append", dest="agy_plugin_dirs", type=Path, default=None)
    p_run.add_argument("--image", default=DEFAULT_IMAGE)
    p_run.add_argument("--auth-mode", choices=("oauth-volume", "api-key"), default="oauth-volume")
    p_run.add_argument("--auth-volume", default=DEFAULT_AUTH_VOLUME)
    p_run.add_argument("--env-file", type=Path, default=None)
    p_run.add_argument("--models-profile", choices=("zero-claude", "3-vendor", "host"), default="zero-claude")
    p_run.add_argument("--models-file", type=Path, default=None)
    p_run.add_argument("--memory-dir", type=Path, default=None)
    p_run.add_argument("--codex-account", default=None, help="Named codex-account profile to stage.")
    p_run.add_argument("--codex-dir", type=Path, default=None, help="Explicit host Codex config/auth dir.")
    p_run.add_argument("--skip-codex-preflight", action="store_true", help="Skip pre-run live Codex auth check.")
    p_run.add_argument(
        "--codex-sandbox",
        choices=("workspace-write", "danger-full-access"),
        default="workspace-write",
        help="Codex CLI sandbox mode inside the disposable Docker container.",
    )
    p_run.add_argument(
        "--codex-auto-orchestration",
        action="store_true",
        help="Stage the bounded pstack-evolve adaptive-swarm + auto audit-cap block into container $CODEX_HOME/AGENTS.md.",
    )
    p_run.add_argument(
        "--codex-max-threads",
        type=int,
        default=None,
        help="Optional [agents].max_concurrent_threads_per_session cap in container Codex config.toml.",
    )
    p_run.add_argument(
        "--codex-agents-md-file",
        type=Path,
        default=None,
        help="Optional host file to stage as container $CODEX_HOME/AGENTS.md.",
    )
    p_run.add_argument(
        "--umask",
        dest="container_umask",
        default=None,
        help="Container umask (3-4 octal digits; default matches host umask, e.g. 0002).",
    )
    p_run.add_argument("--slot", type=int, default=1)
    p_run.add_argument("--timeout-s", type=int, default=10800)
    p_run.add_argument("--score", action="store_true", help="Automatically run score_run.py after container exits.")
    p_run.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    p_run.add_argument("--agy-bin", type=Path, default=None)
    p_run.add_argument("--codex-bin", type=Path, default=None)
    p_run.add_argument("--no-validate", action="store_true")
    p_run.add_argument("--dry-run", action="store_true")

    p_suite = sub.add_parser("run-suite", help="Run multiple independent Docker arms in parallel.")
    p_suite.add_argument("--spec", type=Path, required=True)
    p_suite.add_argument("--tasks-dir", type=Path, default=None)
    p_suite.add_argument("--concurrency", type=int, default=2)
    p_suite.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    p_suite.add_argument("--codex-account", default=None, help="Override codex-account profile for all arms.")
    p_suite.add_argument("--codex-dir", type=Path, default=None, help="Override host Codex dir for all arms.")
    p_suite.add_argument("--skip-codex-preflight", action="store_true", help="Skip pre-suite live Codex auth check.")
    p_suite.add_argument(
        "--umask",
        dest="container_umask",
        default=None,
        help="Override container umask for all arms (default matches host umask).",
    )

    args = parser.parse_args(argv)
    try:
        if args.cmd == "build":
            build_image(image=args.image)
            print(json.dumps({"image": args.image, "status": "built"}))
            return 0
        if args.cmd == "auth-init":
            return auth_init(image=args.image, auth_volume=args.auth_volume, agy_bin=args.agy_bin)
        if args.cmd == "auth-status":
            st = auth_status(
                image=args.image,
                auth_volume=args.auth_volume,
                agy_bin=args.agy_bin,
                host_codex_dir=args.codex_dir,
                codex_account=args.codex_account,
                check_codex=not args.skip_codex,
            )
            print(json.dumps(st, indent=2, sort_keys=True))
            ok = bool(st["authenticated"]) and (
                not args.require_codex or bool(st.get("codex_authenticated", False))
            )
            return 0 if ok else 1
        if args.cmd == "run":
            meta = run_docker_arm(
                runner=args.runner,
                task_dir=args.task_dir,
                tasks_dir=args.tasks_dir,
                arm_label=args.arm_label,
                run_id=args.run_id,
                out_dir=args.out_dir,
                title=args.title,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
                git_ref=args.ref,
                codex_plugin_dirs=args.codex_plugin_dirs,
                codex_marketplace_plugins=args.codex_marketplace_plugins,
                agy_plugin_dirs=args.agy_plugin_dirs,
                image=args.image,
                auth_mode=args.auth_mode,
                auth_volume=args.auth_volume,
                env_file=args.env_file,
                models_profile=args.models_profile,
                models_file=args.models_file,
                memory_dir=args.memory_dir,
                container_run_slot=args.slot,
                timeout_s=args.timeout_s,
                score=args.score,
                repo_root=args.repo_root,
                agy_bin=args.agy_bin,
                codex_bin=args.codex_bin,
                host_codex_dir=args.codex_dir,
                codex_account=args.codex_account,
                require_codex_auth=(
                    not args.skip_codex_preflight
                    and args.auth_mode == "oauth-volume"
                    and (args.runner == "codex" or args.models_profile in ("zero-claude", "3-vendor"))
                ),
                codex_sandbox=args.codex_sandbox,
                codex_auto_orchestration=args.codex_auto_orchestration,
                codex_max_threads=args.codex_max_threads,
                codex_agents_md_file=args.codex_agents_md_file,
                container_umask=args.container_umask,
                validate_plugin=not args.no_validate,
                dry_run=args.dry_run,
            )
            print(json.dumps(meta, indent=2, sort_keys=True))
            return 0 if meta.get("docker_exit_code", 0) == 0 else 1
        if args.cmd == "run-suite":
            res = run_suite(
                args.spec,
                concurrency=args.concurrency,
                repo_root=args.repo_root,
                tasks_dir=args.tasks_dir,
                codex_account=args.codex_account,
                host_codex_dir=args.codex_dir,
                require_codex_auth=not args.skip_codex_preflight,
                container_umask=args.container_umask,
            )
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0 if all(r.get("docker_exit_code", 0) == 0 for r in res) else 1
    except (ValueError, RuntimeError, FileNotFoundError, subprocess.CalledProcessError) as exc:
        print(f"docker_bench: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
