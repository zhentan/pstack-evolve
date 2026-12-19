#!/usr/bin/env python3
"""Multi-harness installer for pstack-evolve and pstack-audit-cap (Antigravity + Codex)."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import fnmatch
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator, Mapping

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.pstack_evolve.adapters import (
    AntigravityAdapter,
    CodexAdapter,
    get_adapters,
    resolve_codex_home,
)
from core.pstack_evolve.adapters._common import resolve_home
from core.pstack_evolve.pointer import (
    DEFAULT_CODEX_MAX_THREADS,
    atomic_write_text,
    ensure_dir_nofollow,
    reject_symlink_chain,
    validate_codex_max_threads,
)
from scripts.build_plugins import build_plugins

SUPPORTED_HARNESSES: tuple[str, ...] = ("antigravity", "codex")
PLUGIN_SPECS: dict[str, dict[str, str]] = {
    "evolve": {
        "source_rel": "plugins/evolve",
        "agy_name": "pstack-evolve",
        "codex_name": "evolve",
        "codex_selector": "evolve@pstack-evolve",
    },
    "audit-cap": {
        "source_rel": "plugins/audit-cap",
        "agy_name": "pstack-audit-cap",
        "codex_name": "audit-cap",
        "codex_selector": "audit-cap@pstack-evolve",
    },
}

IGNORED_NAMES = ("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
SCRIPT_SUFFIXES = (".sh", ".py")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1


def _abspath(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(path)))


def _overlaps(a: Path, b: Path) -> bool:
    ra, rb = a.resolve(), b.resolve()
    return ra == rb or ra in rb.parents or rb in ra.parents


def _check_no_overlap(named_paths: dict[str, Path]) -> None:
    items = list(named_paths.items())
    for i, (name_a, a) in enumerate(items):
        for name_b, b in items[i + 1 :]:
            if _overlaps(a, b):
                raise ValueError(f"{name_a} {a} must not overlap {name_b} {b}")


def _is_ignored(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pattern) for pattern in IGNORED_NAMES)


def _open_nofollow(name: str, flags: int, dir_fd: int | None, label: str) -> int:
    try:
        if dir_fd is None:
            return os.open(name, flags)
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENXIO):
            raise ValueError(f"refusing symlink or special file: {label}") from exc
        raise


def _reject_symlinks(root: Path) -> None:
    if root.is_symlink():
        raise ValueError(f"{root} is a symlink")
    if not root.is_dir():
        raise ValueError(f"{root} is not a directory")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                raise ValueError(f"refusing symlink: {path}")
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError(f"refusing special file: {path}")


def _read_manifest_json_nofollow(root: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read root/plugin.json using O_NOFOLLOW; return (parsed_dict, error_reason)."""
    dir_fd = _open_nofollow(str(root), _DIR_FLAGS, None, str(root))
    try:
        try:
            mf_fd = _open_nofollow("plugin.json", _FILE_FLAGS, dir_fd, str(root / "plugin.json"))
        except FileNotFoundError:
            return None, "missing"
        except ValueError:
            return None, "unsafe"
        with os.fdopen(mf_fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None, "non_regular"
            raw = fh.read()
    finally:
        os.close(dir_fd)

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"invalid_json:{exc}"
    if not isinstance(parsed, dict):
        return None, "non_object"
    return parsed, None


def _read_plugin_manifest(root: Path, expected_name: str) -> dict[str, Any]:
    manifest, err = _read_manifest_json_nofollow(root)
    if err == "missing":
        raise FileNotFoundError(f"{root} has no plugin.json")
    if err is not None or manifest is None:
        raise ValueError(f"{root / 'plugin.json'} is invalid ({err})")
    if manifest.get("name") != expected_name:
        raise ValueError(
            f"{root} is not a {expected_name} plugin (plugin.json name must be {expected_name!r})"
        )
    return manifest


def _check_owned_destination(target: Path, expected_name: str) -> None:
    """Allow replacing target only if absent, empty, or an existing plugin with expected_name."""
    reject_symlink_chain(target)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"refusing to replace symlink {target}")
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"refusing to replace {target}: not a directory")

    dir_fd = _open_nofollow(str(target), _DIR_FLAGS, None, str(target))
    try:
        is_empty = not os.listdir(dir_fd)
    finally:
        os.close(dir_fd)
    if is_empty:
        return

    manifest, err = _read_manifest_json_nofollow(target)
    name = manifest.get("name") if (err is None and manifest is not None) else None
    if name != expected_name:
        raise ValueError(
            f"refusing to replace {target}: not a {expected_name} plugin "
            f"(no plugin.json with name {expected_name!r})"
        )


def _is_script(rel: Path) -> bool:
    parts = rel.parts
    return (
        len(parts) >= 4
        and parts[0] == "skills"
        and parts[2] == "scripts"
        and rel.suffix in SCRIPT_SUFFIXES
    )


def _normalize_modes(root: Path) -> list[str]:
    """Normalize directory modes to 0755, skill scripts to 0755, and regular files to 0644."""
    scripts: list[str] = []
    root.chmod(0o755)
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        mode = os.lstat(path).st_mode
        if stat.S_ISDIR(mode):
            path.chmod(0o755)
        elif not stat.S_ISREG(mode):
            raise ValueError(f"refusing non-regular file in staging: {path}")
        elif _is_script(rel):
            path.chmod(0o755)
            scripts.append(rel.as_posix())
        else:
            path.chmod(0o644)
    return scripts


def _copy_dir_fd(src_fd: int, dst: Path, label: str) -> None:
    os.mkdir(dst, 0o700)
    for name in sorted(os.listdir(src_fd)):
        if _is_ignored(name):
            continue
        entry_label = f"{label}/{name}"
        mode = os.stat(name, dir_fd=src_fd, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            fd = _open_nofollow(name, _DIR_FLAGS, src_fd, entry_label)
            try:
                _copy_dir_fd(fd, dst / name, entry_label)
            finally:
                os.close(fd)
        elif stat.S_ISREG(mode):
            fd = _open_nofollow(name, _FILE_FLAGS, src_fd, entry_label)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError(f"refusing non-regular file: {entry_label}")
                out_fd = os.open(
                    dst / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                )
                with os.fdopen(out_fd, "wb") as fout:
                    with os.fdopen(fd, "rb", closefd=False) as fin:
                        shutil.copyfileobj(fin, fout)
            finally:
                os.close(fd)
        else:
            raise ValueError(f"refusing symlink or special file: {entry_label}")


def _copy_tree_nofollow(src: Path, dst: Path) -> None:
    src_fd = _open_nofollow(str(src), _DIR_FLAGS, None, str(src))
    try:
        _copy_dir_fd(src_fd, dst, str(src))
    finally:
        os.close(src_fd)


def _staging_parent_for_install(install_dir: Path) -> Path:
    parent = install_dir.parent
    grandparent = parent.parent
    if grandparent != parent:
        try:
            gp_st = os.lstat(grandparent)
            p_st = os.lstat(parent)
            if (
                not stat.S_ISLNK(gp_st.st_mode)
                and stat.S_ISDIR(gp_st.st_mode)
                and gp_st.st_dev == p_st.st_dev
                and os.access(grandparent, os.W_OK | os.X_OK)
            ):
                return grandparent
        except OSError:
            pass
    return parent


def _stage_antigravity_plugin(
    src: Path,
    staging_parent: Path,
    expected_name: str,
) -> tuple[Path, Path, dict[str, Any], list[str]]:
    ensure_dir_nofollow(staging_parent)
    staging_root = Path(tempfile.mkdtemp(prefix=f".{expected_name}-staging-", dir=staging_parent))
    staged = staging_root / expected_name
    try:
        _copy_tree_nofollow(src, staged)
        _reject_symlinks(staged)
        manifest = _read_plugin_manifest(staged, expected_name)
        scripts = _normalize_modes(staged)
    except BaseException:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise
    return staging_root, staged, manifest, scripts


@contextlib.contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _rename_noreplace(src: Path, dst: Path) -> None:
    if sys.platform == "linux":
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is not None:
            renameat2.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            renameat2.restype = ctypes.c_int
            rc = renameat2(
                _AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst), _RENAME_NOREPLACE
            )
            if rc == 0:
                return
            err = ctypes.get_errno()
            if err not in (errno.ENOSYS, errno.EINVAL):
                raise OSError(err, os.strerror(err), str(src), None, str(dst))
    st = os.lstat(src)
    if not stat.S_ISDIR(st.st_mode):
        os.link(src, dst, follow_symlinks=False)
        os.unlink(src)
        return
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dst))
    os.replace(src, dst)


def _swap_in(staging_root: Path, staged: Path, target: Path, expected_name: str) -> None:
    previous = staging_root / "previous"
    lock_path = staging_root.parent / f".{expected_name}-swap.lock"
    moved_previous = installed_new = restored_previous = False
    try:
        with _exclusive_lock(lock_path):
            _check_owned_destination(target, expected_name)
            ensure_dir_nofollow(target.parent)
            try:
                if os.path.lexists(target):
                    moved_previous = True
                    try:
                        os.replace(target, previous)
                    except BaseException:
                        moved_previous = os.path.lexists(previous)
                        raise
                    _check_owned_destination(previous, expected_name)
                os.replace(staged, target)
                installed_new = True
            except BaseException as exc:
                if moved_previous and not installed_new:
                    recovery = f"recover it with: mv '{previous}' '{target}'"
                    if os.path.lexists(target):
                        raise RuntimeError(
                            f"{target} appeared while installing ({exc!r}); left it alone. "
                            f"The previous copy is preserved at {previous}; {recovery}"
                        ) from exc
                    try:
                        _rename_noreplace(previous, target)
                        restored_previous = True
                    except BaseException as rollback_exc:
                        raise RuntimeError(
                            f"failed to install {target} ({exc!r}) and failed to restore the previous copy "
                            f"({rollback_exc!r}). The previous copy is preserved at {previous}; {recovery}"
                        ) from rollback_exc
                raise
    finally:
        if (not moved_previous) or installed_new or restored_previous:
            shutil.rmtree(staging_root, ignore_errors=True)
        else:
            shutil.rmtree(staged, ignore_errors=True)


def _resolve_agy_bin(
    agy_bin: str | None,
    active_env: Mapping[str, str],
    home_dir: Path,
) -> str:
    if agy_bin is not None:
        raw = str(agy_bin).strip()
        if not raw:
            raise ValueError("--agy-bin must not be empty")
        if "/" in raw:
            candidate = Path(os.path.expanduser(raw))
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                raise RuntimeError(f"agy binary not found or not executable: {agy_bin}")
            return str(candidate)
        hit = shutil.which(raw, path=active_env.get("PATH", ""))
        if hit:
            return hit
        raise RuntimeError(f"agy binary not found on PATH: {agy_bin}")

    hit = shutil.which("agy", path=active_env.get("PATH", ""))
    if hit:
        return hit
    fb = home_dir / ".local" / "bin" / "agy"
    if fb.is_file() and os.access(fb, os.X_OK):
        return str(fb)
    raise RuntimeError(
        "agy CLI binary not found (install Antigravity CLI, pass --agy-bin, or pass --no-validate)"
    )


def validate_agy_plugin(
    plugin_dir: Path,
    agy_bin: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate an Antigravity plugin directory via `agy plugin validate --strict --json`."""
    cmd = [agy_bin, "plugin", "validate", str(plugin_dir), "--strict", "--json"]
    try:
        proc = subprocess.run(
            cmd,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"could not run {cmd[0]}: {exc}") from exc
    if proc.returncode != 0:
        output = (proc.stdout + "\n" + proc.stderr).strip()
        raise RuntimeError(f"`{' '.join(cmd)}` exited {proc.returncode}\n{output}")
    try:
        parsed = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError:
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def _resolve_real_codex_bin(
    codex_bin: str | None,
    active_env: Mapping[str, str],
) -> str:
    """Resolve the real Codex CLI binary, skipping any `codex-account` wrapper shim."""
    if codex_bin is not None:
        raw = str(codex_bin).strip()
        if not raw:
            raise ValueError("--codex-bin must not be empty")
        if "/" in raw:
            candidate = Path(os.path.expanduser(raw))
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                raise RuntimeError(f"codex binary not found or not executable: {codex_bin}")
            if candidate.resolve().name == "codex-account":
                raise RuntimeError(
                    f"Refusing codex-account wrapper at {codex_bin}; pass the real codex binary."
                )
            return str(candidate)
        name = raw
    else:
        name = "codex"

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
    raise RuntimeError(
        "Real 'codex' CLI binary not found on PATH (ignoring codex-account wrapper)."
    )


def _ensure_dir_if_missing_private(path: Path) -> Path:
    expanded = reject_symlink_chain(path)
    mode = None if expanded.exists() else 0o700
    return ensure_dir_nofollow(expanded, mode=mode)


def _resolve_target_codex_home(
    *,
    codex_home: Path | None,
    codex_account: str | None,
    codex_account_bin: Path | None,
    active_env: Mapping[str, str],
    home_dir: Path,
) -> tuple[Path, str]:
    if codex_home is not None:
        resolved_dir = _ensure_dir_if_missing_private(codex_home)
        return resolved_dir.resolve(), f"explicit:{resolved_dir.name}"

    if codex_account is None:
        env_codex = active_env.get("CODEX_HOME", "").strip()
        if env_codex:
            created = _ensure_dir_if_missing_private(Path(env_codex))
            return created.resolve(), "env:CODEX_HOME"

    resolved, source = resolve_codex_home(
        codex_account=codex_account,
        env=active_env,
        home=home_dir,
        codex_account_bin=codex_account_bin,
    )
    if resolved is not None:
        return resolved, source

    created = _ensure_dir_if_missing_private(home_dir / ".codex")
    return created.resolve(), "default-dot-codex"


def _parse_json_stdout(stdout: str, label: str) -> dict[str, Any]:
    raw = stdout.strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        idx = raw.find("{")
        if idx != -1:
            try:
                parsed = json.loads(raw[idx:])
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    raise RuntimeError(f"Expected JSON object from {label}, got: {raw[:200]!r}")


def _run_codex_plugin_cmd(
    real_codex: str,
    args: list[str],
    codex_home: Path,
    active_env: Mapping[str, str],
) -> dict[str, Any]:
    cmd = [real_codex, "plugin", *args, "--json"]
    sub_env = dict(active_env)
    sub_env["CODEX_HOME"] = str(codex_home)
    try:
        proc = subprocess.run(
            cmd,
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"could not run {real_codex}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"`{' '.join(cmd)}` failed (exit {proc.returncode}): {detail}")
    return _parse_json_stdout(proc.stdout, " ".join(cmd))


def _split_tokens(value: list[str] | tuple[str, ...] | str, label: str) -> list[str]:
    if isinstance(value, str):
        items = [tok.strip().lower() for tok in value.split(",")]
    else:
        items = [str(item).strip().lower() for item in value]
    if not items or any(not tok for tok in items):
        raise ValueError(f"Invalid {label} specification: {value!r}")
    return items


def _normalize_harnesses(
    harnesses: list[str] | tuple[str, ...] | str,
    active_env: Mapping[str, str],
    home_dir: Path,
) -> list[str]:
    raw_items = _split_tokens(harnesses, "harnesses")
    expanded: list[str] = []
    for tok in raw_items:
        if tok == "all":
            expanded.extend(SUPPORTED_HARNESSES)
        elif tok == "auto":
            detected = [
                adapter.name
                for adapter in get_adapters("auto", env=active_env, home=home_dir)
                if adapter.name in SUPPORTED_HARNESSES
            ]
            if not detected:
                raise ValueError(
                    "Auto-detected no supported harnesses (pass --harness antigravity|codex|all)."
                )
            expanded.extend(detected)
        elif tok in SUPPORTED_HARNESSES:
            expanded.append(tok)
        else:
            raise ValueError(
                f"Unsupported harness {tok!r}; expected 'antigravity', 'codex', 'all', or 'auto'."
            )

    deduped: list[str] = []
    for name in expanded:
        if name not in deduped:
            deduped.append(name)
    return deduped


def _normalize_plugins(plugins: list[str] | tuple[str, ...] | str) -> list[str]:
    raw_items = _split_tokens(plugins, "plugins")
    expanded: list[str] = []
    for tok in raw_items:
        if tok == "all":
            expanded.extend(PLUGIN_SPECS.keys())
        elif tok in PLUGIN_SPECS:
            expanded.append(tok)
        else:
            raise ValueError(
                f"Unknown plugin {tok!r}; expected one of {', '.join(PLUGIN_SPECS)}."
            )

    deduped: list[str] = []
    for name in expanded:
        if name not in deduped:
            deduped.append(name)
    return deduped


def _install_bin_shim(bin_dir: Path, cli_target: Path) -> dict[str, Any]:
    if cli_target.is_symlink() or not cli_target.is_file():
        raise FileNotFoundError(f"CLI entrypoint not found for wrapper shim: {cli_target}")
    bin_abs = reject_symlink_chain(bin_dir)
    shim_path = bin_abs / "pstack-evolve"
    if shim_path.is_symlink():
        raise ValueError(f"refusing to overwrite symlink shim: {shim_path}")
    if shim_path.exists():
        fd = _open_nofollow(str(shim_path), _FILE_FLAGS, None, str(shim_path))
        try:
            with os.fdopen(fd, "rb") as fh:
                if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    raise ValueError(f"refusing to overwrite non-regular file: {shim_path}")
                head = fh.read(4096).decode("utf-8", errors="replace")
        except OSError as exc:
            raise ValueError(f"cannot inspect existing shim {shim_path}: {exc}") from exc
        if "pstack_evolve" not in head and "pstack-evolve" not in head:
            raise ValueError(f"refusing to overwrite foreign binary at {shim_path}")

    content = (
        "#!/usr/bin/env sh\n"
        "# Managed by pstack-evolve installer\n"
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(cli_target))} \"$@\"\n"
    )
    atomic_write_text(shim_path, content, mode=0o755)
    return {
        "path": str(shim_path),
        "target": str(cli_target),
        "mode": "0755",
    }


def _resolve_memory_and_projects(
    *,
    memory_dir: Path | None,
    projects_root: Path | None,
    active_env: Mapping[str, str],
    home_dir: Path,
) -> tuple[Path, Path]:
    proot = (
        _abspath(projects_root)
        if projects_root is not None
        else (home_dir / "Projects")
    )
    if memory_dir is not None:
        mem = _abspath(memory_dir)
    elif active_env.get("PSTACK_MEMORY_DIR", "").strip():
        mem = _abspath(Path(active_env["PSTACK_MEMORY_DIR"].strip()))
    else:
        mem = proot / ".pstack-evolve" / "memory"
    return mem, proot


def install_plugins(
    *,
    harnesses: list[str] | tuple[str, ...] | str,
    plugins: list[str] | tuple[str, ...] | str = ("evolve", "audit-cap"),
    repo_root: Path | None = None,
    agy_plugins_dir: Path | None = None,
    codex_home: Path | None = None,
    bin_dir: Path | None = None,
    write_pointer: bool = False,
    write_schedule: bool = False,
    enable_auto_swarm: bool = False,
    codex_max_threads: int | None = None,
    schedule_harness: str | None = None,
    memory_dir: Path | None = None,
    projects_root: Path | None = None,
    validate: bool = True,
    agy_bin: str | None = None,
    codex_bin: str | None = None,
    codex_account: str | None = None,
    codex_account_bin: Path | None = None,
    rule_path: Path | None = None,
    agents_path: Path | None = None,
    sidecar_dir: Path | None = None,
    systemd_dir: Path | None = None,
    config_path: Path | None = None,
    schedule_format: str = "systemd",
    tz: str | None = None,
    cron: str = "0 23 * * *",
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    verify_bundle: bool = True,
) -> dict[str, Any]:
    """Install self-contained pstack-evolve and/or pstack-audit-cap plugins for Antigravity and Codex."""
    active_env = os.environ if env is None else env
    home_dir = resolve_home(home, active_env)
    root = _abspath(repo_root if repo_root is not None else _REPO_ROOT)

    target_harnesses = _normalize_harnesses(harnesses, active_env, home_dir)
    target_plugins = _normalize_plugins(plugins)

    if (write_pointer or write_schedule) and "evolve" not in target_plugins:
        raise ValueError(
            "write_pointer and write_schedule require 'evolve' in plugins "
            "(audit-cap intentionally adds zero global rule or scheduler bloat)."
        )

    if codex_max_threads is not None and not enable_auto_swarm:
        raise ValueError("codex_max_threads requires enable_auto_swarm=True (--enable-auto-swarm).")
    if enable_auto_swarm:
        if "codex" not in target_harnesses:
            raise ValueError("--enable-auto-swarm requires 'codex' in target harnesses.")
        if "audit-cap" not in target_plugins:
            raise ValueError("--enable-auto-swarm requires 'audit-cap' in target plugins.")
        validate_codex_max_threads(
            codex_max_threads if codex_max_threads is not None else DEFAULT_CODEX_MAX_THREADS
        )

    sched_harness: str | None = None
    if write_schedule:
        if schedule_harness is not None:
            cand = str(schedule_harness).strip().lower()
            if cand not in SUPPORTED_HARNESSES:
                raise ValueError(f"Unsupported schedule_harness: {schedule_harness!r}")
            if cand not in target_harnesses:
                raise ValueError(
                    f"schedule_harness {cand!r} is not in selected harnesses {target_harnesses!r}"
                )
            sched_harness = cand
        else:
            sched_harness = (
                "antigravity" if "antigravity" in target_harnesses else target_harnesses[0]
            )

    if verify_bundle and (root / "core").is_dir():
        build_plugins(repo_root=root, check=True)

    for plugin_key in target_plugins:
        src_dir = root / PLUGIN_SPECS[plugin_key]["source_rel"]
        _reject_symlinks(src_dir)

    result: dict[str, Any] = {
        "ok": True,
        "repo_root": str(root),
        "harnesses": target_harnesses,
        "plugins": target_plugins,
        "pointers": [],
        "schedules": [],
    }

    installed_agy_evolve_dir: Path | None = None
    installed_codex_evolve_dir: Path | None = None
    resolved_codex_home: Path | None = None
    real_codex_bin: str | None = None

    # 1. Antigravity hardened atomic install + strict CLI validation
    if "antigravity" in target_harnesses:
        plugins_dir = (
            _abspath(agy_plugins_dir)
            if agy_plugins_dir is not None
            else (home_dir / ".gemini" / "config" / "plugins")
        )
        reject_symlink_chain(plugins_dir)

        resolved_agy = _resolve_agy_bin(agy_bin, active_env, home_dir) if validate else None

        # Pre-flight all sources and targets before staging or swapping any plugin.
        agy_plans: list[tuple[str, str, Path, Path]] = []
        for plugin_key in target_plugins:
            spec = PLUGIN_SPECS[plugin_key]
            src_dir = root / spec["source_rel"]
            agy_name = spec["agy_name"]
            target_dir = plugins_dir / agy_name
            _read_plugin_manifest(src_dir, agy_name)
            _check_no_overlap({"source": src_dir, "install-dir": target_dir})
            _check_owned_destination(target_dir, agy_name)
            agy_plans.append((plugin_key, agy_name, src_dir, target_dir))

        ensure_dir_nofollow(plugins_dir)
        staged_items: list[tuple[str, str, Path, Path, Path, dict[str, Any]]] = []
        try:
            for plugin_key, agy_name, src_dir, target_dir in agy_plans:
                staging_parent = _staging_parent_for_install(target_dir)
                staging_root, staged, manifest, _ = _stage_antigravity_plugin(
                    src_dir, staging_parent, agy_name
                )
                staged_items.append(
                    (plugin_key, agy_name, target_dir, staging_root, staged, manifest)
                )
                if validate and resolved_agy is not None:
                    validate_agy_plugin(staged, resolved_agy, env=active_env)
        except BaseException:
            for _, _, _, s_root, _, _ in staged_items:
                shutil.rmtree(s_root, ignore_errors=True)
            raise

        agy_installed: dict[str, Any] = {}
        for plugin_key, agy_name, target_dir, staging_root, staged, manifest in staged_items:
            _swap_in(staging_root, staged, target_dir, agy_name)
            agy_installed[plugin_key] = {
                "name": agy_name,
                "path": str(target_dir),
                "version": str(manifest.get("version", "")),
                "validated": validate,
            }
            if plugin_key == "evolve":
                installed_agy_evolve_dir = target_dir

        result["antigravity"] = {
            "plugins_dir": str(plugins_dir),
            "plugins": agy_installed,
        }

    # 2. Codex marketplace + plugin cache install in resolved CODEX_HOME
    if "codex" in target_harnesses:
        mkt_path = root / ".agents" / "plugins" / "marketplace.json"
        if mkt_path.is_symlink() or not mkt_path.is_file():
            raise FileNotFoundError(f"Missing Codex marketplace manifest: {mkt_path}")
        real_codex_bin = _resolve_real_codex_bin(codex_bin, active_env)
        resolved_codex_home, codex_source = _resolve_target_codex_home(
            codex_home=codex_home,
            codex_account=codex_account,
            codex_account_bin=codex_account_bin,
            active_env=active_env,
            home_dir=home_dir,
        )

        mkt_resp = _run_codex_plugin_cmd(
            real_codex_bin,
            ["marketplace", "add", str(root)],
            resolved_codex_home,
            active_env,
        )
        codex_installed: dict[str, Any] = {}
        for plugin_key in target_plugins:
            spec = PLUGIN_SPECS[plugin_key]
            add_resp = _run_codex_plugin_cmd(
                real_codex_bin,
                ["add", spec["codex_selector"]],
                resolved_codex_home,
                active_env,
            )
            installed_path_raw = add_resp.get("installedPath")
            if isinstance(installed_path_raw, str) and installed_path_raw:
                inst_path = Path(installed_path_raw)
                if not inst_path.is_dir():
                    raise RuntimeError(
                        f"Codex reported installedPath {inst_path}, but directory does not exist"
                    )
                if plugin_key == "evolve":
                    installed_codex_evolve_dir = inst_path
            codex_installed[plugin_key] = add_resp

        result["codex"] = {
            "codex_home": str(resolved_codex_home),
            "codex_home_source": codex_source,
            "codex_bin": real_codex_bin,
            "marketplace": mkt_resp,
            "plugins": codex_installed,
        }
        if enable_auto_swarm:
            effective_threads = (
                codex_max_threads if codex_max_threads is not None else DEFAULT_CODEX_MAX_THREADS
            )
            result["codex_auto_orchestration"] = CodexAdapter().install_auto_orchestration(
                max_threads=effective_threads,
                update_config=True,
                env=active_env,
                home=home_dir,
                codex_home=resolved_codex_home,
                codex_account=codex_account,
                codex_account_bin=codex_account_bin,
                agents_path=agents_path,
            )

    # Resolve bundled cli.py path per harness for shim and/or schedules.
    def _resolve_cli_target(*preferred_dirs: Path | None) -> Path:
        candidates = [
            plug_dir / "lib" / "pstack_evolve" / "cli.py"
            for plug_dir in preferred_dirs
            if plug_dir is not None
        ]
        candidates.append(root / "plugins" / "evolve" / "lib" / "pstack_evolve" / "cli.py")
        candidates.append(root / "core" / "pstack_evolve" / "cli.py")
        return next((p for p in candidates if p.is_file() and not p.is_symlink()), candidates[-1])

    agy_cli_target = _resolve_cli_target(installed_agy_evolve_dir)
    codex_cli_target = _resolve_cli_target(installed_codex_evolve_dir)
    cli_target = _resolve_cli_target(installed_agy_evolve_dir, installed_codex_evolve_dir)

    # 3. Optional 0755 pstack-evolve CLI wrapper shim
    if bin_dir is not None:
        result["bin_shim"] = _install_bin_shim(bin_dir, cli_target)

    # 4. Optional <=500 B pointers and single-scheduler coordination
    if write_pointer or write_schedule:
        mem_abs, proot_abs = _resolve_memory_and_projects(
            memory_dir=memory_dir,
            projects_root=projects_root,
            active_env=active_env,
            home_dir=home_dir,
        )

        if write_pointer:
            for h in target_harnesses:
                if h == "antigravity":
                    pr = AntigravityAdapter().install_pointer(
                        mem_abs,
                        env=active_env,
                        home=home_dir,
                        rule_path=rule_path,
                    )
                else:
                    pr = CodexAdapter().install_pointer(
                        mem_abs,
                        env=active_env,
                        home=home_dir,
                        codex_home=resolved_codex_home,
                        codex_account=codex_account,
                        codex_account_bin=codex_account_bin,
                        agents_path=agents_path,
                    )
                result["pointers"].append(
                    {
                        "harness": pr.harness,
                        "path": str(pr.path),
                        "bytes": pr.bytes,
                        "changed": pr.changed,
                    }
                )

        if write_schedule and sched_harness is not None:
            if sched_harness == "antigravity":
                sr = AntigravityAdapter().install_schedule(
                    mem_abs,
                    projects_root=proot_abs,
                    plugin_dir=installed_agy_evolve_dir,
                    sidecar_dir=sidecar_dir,
                    config_path=config_path,
                    cli_path=agy_cli_target,
                    tz=tz,
                    cron=cron,
                    env=active_env,
                    home=home_dir,
                )
            else:
                sr = CodexAdapter().install_schedule(
                    mem_abs,
                    projects_root=proot_abs,
                    cli_path=codex_cli_target,
                    systemd_dir=systemd_dir,
                    schedule_format=schedule_format,
                    cron=cron,
                    codex_bin=real_codex_bin or "codex",
                    codex_home=resolved_codex_home,
                    codex_account=codex_account,
                    codex_account_bin=codex_account_bin,
                    env=active_env,
                    home=home_dir,
                )
            result["schedules"].append(
                {
                    "harness": sr.harness,
                    "written_paths": [str(p) for p in sr.written_paths],
                    "activation_hint": sr.activation_hint,
                    "warnings": sr.warnings,
                }
            )

    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install self-contained pstack-evolve and pstack-audit-cap plugins for Antigravity and Codex."
    )
    parser.add_argument(
        "--harness",
        "--harnesses",
        default="auto",
        dest="harnesses",
        help="Target harness(es): antigravity, codex, all, auto, or comma-separated list (default: auto).",
    )
    parser.add_argument(
        "--plugins",
        default="evolve,audit-cap",
        help="Comma-separated plugin list from {evolve,audit-cap} or 'all' (default: evolve,audit-cap).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_REPO_ROOT,
        help="pstack-evolve repository root (default: parent of scripts/).",
    )
    parser.add_argument("--agy-plugins-dir", type=Path, default=None)
    parser.add_argument("--codex-home", "--codex-dir", type=Path, default=None, dest="codex_home")
    parser.add_argument("--codex-account", default=None)
    parser.add_argument("--bin-dir", type=Path, default=None)
    parser.add_argument("--write-pointer", action="store_true")
    parser.add_argument("--write-schedule", action="store_true")
    parser.add_argument(
        "--enable-auto-swarm",
        action="store_true",
        help="Opt-in: write bounded adaptive-swarm + auto audit-cap block (<=700 B) into Codex AGENTS.md and cap [agents].max_concurrent_threads_per_session in config.toml.",
    )
    parser.add_argument(
        "--codex-max-threads",
        type=int,
        default=None,
        help="Concurrent subagent cap (1..32, default 6) when --enable-auto-swarm is passed.",
    )
    parser.add_argument("--schedule-harness", choices=("antigravity", "codex"), default=None)
    parser.add_argument("--memory-dir", type=Path, default=None)
    parser.add_argument("--projects-root", type=Path, default=None)
    parser.add_argument("--rule-path", type=Path, default=None)
    parser.add_argument("--agents-path", type=Path, default=None)
    parser.add_argument("--sidecar-dir", type=Path, default=None)
    parser.add_argument("--systemd-dir", type=Path, default=None)
    parser.add_argument("--schedule-format", choices=("systemd", "cron"), default="systemd")
    parser.add_argument("--tz", default=None)
    parser.add_argument("--cron", default="0 23 * * *")
    parser.add_argument("--no-validate", action="store_true")
    parser.add_argument("--no-verify-bundle", action="store_true")
    parser.add_argument("--agy-bin", default=None)
    parser.add_argument("--codex-bin", default=None)
    parser.add_argument("--json", action="store_true", help="Output summary as JSON (default).")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        res = install_plugins(
            harnesses=args.harnesses,
            plugins=args.plugins,
            repo_root=args.repo_root,
            agy_plugins_dir=args.agy_plugins_dir,
            codex_home=args.codex_home,
            bin_dir=args.bin_dir,
            write_pointer=args.write_pointer,
            write_schedule=args.write_schedule,
            enable_auto_swarm=args.enable_auto_swarm,
            codex_max_threads=args.codex_max_threads,
            schedule_harness=args.schedule_harness,
            memory_dir=args.memory_dir,
            projects_root=args.projects_root,
            validate=not args.no_validate,
            agy_bin=args.agy_bin,
            codex_bin=args.codex_bin,
            codex_account=args.codex_account,
            rule_path=args.rule_path,
            agents_path=args.agents_path,
            sidecar_dir=args.sidecar_dir,
            systemd_dir=args.systemd_dir,
            schedule_format=args.schedule_format,
            tz=args.tz,
            cron=args.cron,
            verify_bundle=not args.no_verify_bundle,
        )
    except (ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
        print(f"install: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
