"""Pluggable harness adapters and discovery registry."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from ._common import (
    HarnessAdapter,
    NormalizedSession,
    PointerResult,
    ScanBatch,
    ScheduleResult,
)
from .antigravity import AntigravityAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter, resolve_codex_home

ADAPTER_ORDER: tuple[str, ...] = ("antigravity", "codex", "claude")
ADAPTER_REGISTRY: dict[str, type[AntigravityAdapter] | type[CodexAdapter] | type[ClaudeAdapter]] = {
    "antigravity": AntigravityAdapter,
    "codex": CodexAdapter,
    "claude": ClaudeAdapter,
}


def get_adapters(
    spec: str = "auto",
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[HarnessAdapter]:
    """Return adapter instances matching 'auto', 'all', or comma-separated harness names."""
    raw = spec.strip().lower()
    if not raw:
        raise ValueError(f"Invalid adapter specification: {spec!r}")
    if raw == "auto":
        adapters: list[HarnessAdapter] = []
        for name in ADAPTER_ORDER:
            inst = ADAPTER_REGISTRY[name]()
            if inst.detect(env, home):
                adapters.append(inst)
        return adapters
    if raw == "all":
        return [ADAPTER_REGISTRY[name]() for name in ADAPTER_ORDER]

    tokens = [part.strip() for part in raw.split(",")]
    if not tokens or any(not tok for tok in tokens):
        raise ValueError(f"Invalid adapter specification: {spec!r}")

    selected: list[HarnessAdapter] = []
    seen: set[str] = set()
    for tok in tokens:
        cls = ADAPTER_REGISTRY.get(tok)
        if cls is None:
            raise ValueError(f"Unknown harness adapter: {tok!r}")
        if tok not in seen:
            seen.add(tok)
            selected.append(cls())
    return selected


__all__ = [
    "ADAPTER_ORDER",
    "ADAPTER_REGISTRY",
    "AntigravityAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "HarnessAdapter",
    "NormalizedSession",
    "PointerResult",
    "ScanBatch",
    "ScheduleResult",
    "get_adapters",
    "resolve_codex_home",
]
