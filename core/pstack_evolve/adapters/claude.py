"""Claude Code Phase 2 adapter stub implementing the HarnessAdapter protocol."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from ..pointer import POINTER_MAX_BYTES, upsert_marked_pointer
from ._common import PointerResult, ScanBatch, ScheduleResult, resolve_home


class ClaudeAdapter:
    """Phase 2 stub adapter for Claude Code (~/.claude + CLAUDE.md)."""

    name = "claude"

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
    ) -> bool:
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)
        claude_dir = home_dir / ".claude"
        return claude_dir.is_dir() and not claude_dir.is_symlink()

    def install_pointer(
        self,
        memory_dir: Path,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        claude_md_path: Path | None = None,
        **kwargs: Any,
    ) -> PointerResult:
        del kwargs
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)
        target = (
            Path(os.path.abspath(os.path.expanduser(claude_md_path)))
            if claude_md_path is not None
            else (home_dir / ".claude" / "CLAUDE.md")
        )
        res = upsert_marked_pointer(target, memory_dir)
        block_bytes = int(res["block_bytes"])
        if block_bytes > POINTER_MAX_BYTES:
            raise ValueError(f"Claude pointer block exceeds {POINTER_MAX_BYTES} B")
        return PointerResult(
            harness=self.name,
            path=Path(res["path"]),
            bytes=block_bytes,
            changed=bool(res["changed"]),
        )

    def install_schedule(
        self,
        memory_dir: Path,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        **kwargs: Any,
    ) -> ScheduleResult:
        del memory_dir, env, home, kwargs
        return ScheduleResult(
            harness=self.name,
            written_paths=[],
            activation_hint="",
            warnings=["Claude Code scheduler is a Phase 2 stub; not implemented in Phase 1."],
        )

    def scan_sessions(
        self,
        projects_root: Path,
        memory_dir: Path,
        since_utc: datetime | None = None,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        **kwargs: Any,
    ) -> ScanBatch:
        del projects_root, memory_dir, since_utc, env, home, kwargs
        return ScanBatch(
            harness=self.name,
            sessions=[],
            partial_discovery=True,
            warnings=["Claude Code adapter is a Phase 2 stub; session scanning is not yet implemented."],
        )
