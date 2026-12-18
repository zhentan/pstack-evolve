"""Atomic file writes and <=500-byte pointer management for Antigravity and Codex."""

from __future__ import annotations

import errno
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

POINTER_MAX_BYTES = 500
MARKER_BEGIN = "<!-- BEGIN pstack-evolve-memory -->"
MARKER_END = "<!-- END pstack-evolve-memory -->"
_STANDALONE_FRONTMATTER = "---\ntrigger: always_on\n---\n"
_BODY_LINE_OVERHEAD = 10


def _normalize_path(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(path)))


def reject_symlink_chain(path: Path) -> Path:
    """Reject path or any existing ancestor component that is a symlink."""
    expanded = _normalize_path(path)
    cur = Path(expanded.anchor)
    for part in expanded.parts[1:]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"cannot inspect path {cur}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"refusing symlink in path chain: {cur}")
    return expanded


def ensure_dir_nofollow(path: Path, *, mode: int | None = None) -> Path:
    """Ensure directory exists with no symlinks in its path chain, optionally setting permissions."""
    target = reject_symlink_chain(path)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)

    # Create missing segments one by one so newly created directories use private permissions when requested.
    cur = Path(target.anchor)
    for part in target.parts[1:]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            try:
                os.mkdir(cur, mode if mode is not None else 0o755)
            except FileExistsError:
                st = os.lstat(cur)
                if stat.S_ISLNK(st.st_mode):
                    raise ValueError(f"refusing symlink in directory path: {cur}")
                if not stat.S_ISDIR(st.st_mode):
                    raise ValueError(f"path component is not a directory: {cur}")
            continue
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"refusing symlink in directory path: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"path component is not a directory: {cur}")

    try:
        dir_fd = os.open(target, os.O_RDONLY | o_directory | o_nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symlink directory: {target}") from exc
        raise ValueError(f"path is not a real directory: {target}") from exc
    try:
        if mode is not None:
            os.fchmod(dir_fd, mode)
    finally:
        os.close(dir_fd)
    return target


def _open_parent_dir_nofollow(parent: Path) -> int:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    try:
        return os.open(parent, os.O_RDONLY | o_directory | o_nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symlink parent directory: {parent}") from exc
        raise ValueError(f"parent is not an accessible directory: {parent}") from exc


def _inspect_existing_target_nofollow(
    parent_fd: int, dest: Path
) -> tuple[int | None, bytes | None]:
    """Open dest relative to parent_fd with O_NOFOLLOW; return (mode, None) or raise ValueError."""
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    try:
        target_fd = os.open(dest.name, os.O_RDONLY | o_nofollow | o_nonblock, dir_fd=parent_fd)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing to overwrite symlink: {dest}") from exc
        raise
    try:
        st = os.fstat(target_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing non-regular file target: {dest}")
        mode = stat.S_IMODE(st.st_mode)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(target_fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return mode, b"".join(chunks)
    finally:
        os.close(target_fd)


def atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> None:
    """Atomically write UTF-8 text via mkstemp + fsync + os.replace with O_NOFOLLOW symlink checks."""
    dest = reject_symlink_chain(path)
    if not dest.name:
        raise ValueError(f"invalid destination path: {path}")

    ensure_dir_nofollow(dest.parent)
    parent_fd = _open_parent_dir_nofollow(dest.parent)
    tmp_path: Path | None = None
    fd: int | None = None
    try:
        existing_mode, _ = _inspect_existing_target_nofollow(parent_fd, dest)
        effective_mode = mode if mode is not None else (existing_mode if existing_mode is not None else 0o600)

        raw = content.encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.tmp-", dir=str(dest.parent))
        tmp_path = Path(tmp_name)
        os.fchmod(fd, effective_mode)
        with os.fdopen(fd, "wb") as fh:
            fd = None
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
        try:
            os.fsync(parent_fd)
        except OSError:
            pass
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    finally:
        os.close(parent_fd)


def render_pointer_body(memory_dir: Path) -> str:
    """Render concise progressive-read memory pointer body within the <=500 B budget."""
    mem = str(_normalize_path(memory_dir))
    if any(ch in mem for ch in ("\x00", "\n", "\r")):
        raise ValueError("memory_dir path must not contain newlines or NUL bytes")
    max_body_bytes = POINTER_MAX_BYTES - len(MARKER_BEGIN) - len(MARKER_END) - _BODY_LINE_OVERHEAD

    standard = (
        "# Workspace Memory (pstack-evolve)\n"
        f"Private memory: `{mem}`.\n"
        "- Read `me.md`, `voice.md`, `facts.md`, `taste.md`, `projects/<repo>.md` **on demand** when relevant.\n"
        "- Append `YYYY-MM-DD` facts; flag conflicts; keep <=80 lines.\n"
        "- Never copy private memory to public repos or push publicly. Ask before irreversible actions.\n"
    )
    if len(standard.encode("utf-8")) <= max_body_bytes:
        return standard

    compact = (
        "# Workspace Memory\n"
        f"Memory: `{mem}`.\n"
        "- Read `me.md`, `voice.md`, `facts.md`, `taste.md`, `projects/<repo>.md` on demand.\n"
        "- Append dated facts; keep <=80 lines; never leak publicly; ask before irreversible actions.\n"
    )
    if len(compact.encode("utf-8")) <= max_body_bytes:
        return compact

    raise ValueError(
        f"memory pointer exceeds {POINTER_MAX_BYTES} byte cap for memory_dir {mem!r}"
    )


def write_standalone_pointer(path: Path, memory_dir: Path) -> dict[str, Any]:
    """Write Antigravity always_on memory pointer rule (<=500 B, mode 0600)."""
    dest = _normalize_path(path)
    mem_abs = _normalize_path(memory_dir)
    content = _STANDALONE_FRONTMATTER + render_pointer_body(mem_abs)
    content_bytes = len(content.encode("utf-8"))
    if content_bytes > POINTER_MAX_BYTES:
        raise ValueError(
            f"standalone pointer exceeds {POINTER_MAX_BYTES} bytes ({content_bytes} B)"
        )
    atomic_write_text(dest, content, mode=0o600)
    return {
        "path": str(dest),
        "memory_dir": str(mem_abs),
        "bytes": content_bytes,
        "mode": "0600",
    }


def _read_existing_text_nofollow(dest: Path) -> tuple[str | None, int | None]:
    if not dest.parent.exists():
        reject_symlink_chain(dest)
        return None, None
    reject_symlink_chain(dest)
    parent_fd = _open_parent_dir_nofollow(dest.parent)
    try:
        mode, raw = _inspect_existing_target_nofollow(parent_fd, dest)
    finally:
        os.close(parent_fd)
    if raw is None:
        return None, None
    try:
        return raw.decode("utf-8"), mode
    except UnicodeDecodeError as exc:
        raise ValueError(f"target file is not valid UTF-8: {dest}") from exc


def upsert_marked_pointer(path: Path, memory_dir: Path) -> dict[str, Any]:
    """Insert or replace the bounded marker block in AGENTS.md without clobbering surrounding prose."""
    dest = _normalize_path(path)
    mem_abs = _normalize_path(memory_dir)
    body = render_pointer_body(mem_abs)

    existing_text, existing_mode = _read_existing_text_nofollow(dest)
    eol = "\r\n" if (existing_text is not None and "\r\n" in existing_text) else "\n"
    body_norm = body.replace("\r\n", "\n").replace("\n", eol)
    block = f"{MARKER_BEGIN}{eol}{body_norm}{MARKER_END}"
    block_bytes = len(block.encode("utf-8"))
    if block_bytes > POINTER_MAX_BYTES:
        raise ValueError(
            f"marker block exceeds {POINTER_MAX_BYTES} bytes ({block_bytes} B)"
        )

    if existing_text is None:
        new_text = block + eol
        action = "created"
    else:
        begin_count = existing_text.count(MARKER_BEGIN)
        end_count = existing_text.count(MARKER_END)
        if begin_count != end_count or begin_count > 1:
            raise ValueError(
                f"malformed pstack-evolve-memory markers in {dest}: "
                f"begin={begin_count}, end={end_count}"
            )
        if begin_count == 1:
            begin_idx = existing_text.index(MARKER_BEGIN)
            end_idx = existing_text.index(MARKER_END)
            if end_idx < begin_idx:
                raise ValueError(
                    f"malformed pstack-evolve-memory markers in {dest}: END precedes BEGIN"
                )
            before = existing_text[:begin_idx]
            after = existing_text[end_idx + len(MARKER_END) :]
            new_text = before + block + (after if after else eol)
            action = "unchanged" if new_text == existing_text else "updated"
        elif existing_text == "":
            new_text = block + eol
            action = "appended"
        else:
            if existing_text.endswith(("\r\n\r\n", "\n\n")):
                sep = ""
            elif existing_text.endswith(("\r\n", "\n")):
                sep = eol
            else:
                sep = eol + eol
            new_text = existing_text + sep + block + eol
            action = "appended"

    changed = existing_text is None or new_text != existing_text
    if changed:
        atomic_write_text(dest, new_text, mode=existing_mode if existing_mode is not None else 0o600)

    return {
        "path": str(dest),
        "memory_dir": str(mem_abs),
        "action": action,
        "changed": changed,
        "block_bytes": block_bytes,
        "total_bytes": len(new_text.encode("utf-8")),
    }
