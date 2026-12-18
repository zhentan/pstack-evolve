"""Secret redaction helpers for transcripts, inbox items, and memory artifacts."""

from __future__ import annotations

import math
import re
from collections import Counter

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_SECRET_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (
        re.compile(r"(?i)(\bAuthorization\s*:\s*(?:Bearer|Basic|Token)\s+)[A-Za-z0-9._~+/=-]{8,}"),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "[REDACTED]"),
    (re.compile(r"(https?://[^/\s:@]+:)[^@\s/]+(@)"), r"\1[REDACTED]\2"),
    (
        re.compile(r'(?i)(["\']?x-(?:antigravity|codeium)-csrf-token["\']?\s*[:=]\s*["\']?)[^"\'\s`,;]+'),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r'(?i)(["\']?(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token)["\']?\s*[:=]\s*)"[^"\n]*"'
        ),
        r'\1"[REDACTED]"',
    ),
    (
        re.compile(
            r"(?i)([\"']?(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token)[\"']?\s*[:=]\s*)'[^'\n]*'"
        ),
        r"\1'[REDACTED]'",
    ),
    (
        re.compile(
            r'(?i)(\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token)\s*[:=]\s*)[^\s"\'`,;]+'
        ),
        r"\1[REDACTED]",
    ),
)
_HIGH_ENTROPY_CANDIDATE_RE = re.compile(
    r"(?<![/\\A-Za-z0-9._-])[A-Za-z0-9+/=_-]{32,}(?![/\\A-Za-z0-9._-])"
)


def _shannon_entropy(token: str) -> float:
    counts = Counter(token)
    length = len(token)
    if length == 0:
        return 0.0
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _is_likely_secret_token(token: str) -> bool:
    if len(token) < 32 or "/" in token or "." in token:
        return False
    classes = (
        any(c.isupper() for c in token)
        + any(c.islower() for c in token)
        + any(c.isdigit() for c in token)
    )
    if classes < 2:
        return False
    return _shannon_entropy(token) >= 4.0


def redact_secrets(text: str) -> str:
    """Scrub API keys, JWTs, auth headers, CSRF tokens, URL creds, PEM keys, and high-entropy secrets."""
    cleaned = _PEM_BLOCK_RE.sub("[REDACTED]", text)
    for pattern, replacement in _SECRET_RULES:
        cleaned = pattern.sub(replacement, cleaned)

    def _scrub_entropy(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok == "[REDACTED]":
            return tok
        return "[REDACTED]" if _is_likely_secret_token(tok) else tok

    return _HIGH_ENTROPY_CANDIDATE_RE.sub(_scrub_entropy, cleaned)
