"""Secret redaction, pointer management, and memory repository scaffolding."""

from __future__ import annotations

from .memory import init_memory_repo
from .pointer import (
    MARKER_BEGIN,
    MARKER_END,
    POINTER_MAX_BYTES,
    atomic_write_text,
    render_pointer_body,
    upsert_marked_pointer,
    write_standalone_pointer,
)
from .redact import redact_secrets

__version__ = "0.1.0"

__all__ = [
    "MARKER_BEGIN",
    "MARKER_END",
    "POINTER_MAX_BYTES",
    "__version__",
    "atomic_write_text",
    "init_memory_repo",
    "redact_secrets",
    "render_pointer_body",
    "upsert_marked_pointer",
    "write_standalone_pointer",
]
