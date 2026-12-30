"""Shared secret-redaction patterns and helpers across AGY Dashboard modules."""

from __future__ import annotations

import re

# Matches ?api_key=..., ?key=..., &token=..., &access_key=..., &secret=..., &ticket=...
_SECRET_QUERY_RE = re.compile(
    r"([?&](?:api[_-]?key|key|token|access[_-]?key|secret|ticket)=)[^&\s\"']+",
    re.IGNORECASE,
)
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAQ\.[A-Za-z0-9_.-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{10,}", re.IGNORECASE),
    re.compile(
        r"\b[A-Za-z0-9_]*(?:api[_-]?key|token|secret)\s*[:=]\s*['\"]?[A-Za-z0-9._-]{8,}['\"]?",
        re.IGNORECASE,
    ),
)

_SECRET_ENV_RE = re.compile(
    r"([A-Za-z0-9_]*(?:TOKEN|KEY|SECRET|PASS|AUTH|CRED)[A-Za-z0-9_]*)=(?!REDACTED(?:[&\s\"']|$))\S+",
    re.IGNORECASE,
)
_URL_TOKEN_RE = re.compile(
    r"(colab-runtime-proxy-token=|token=|[?&](?:api[_-]?key|key)=)[A-Za-z0-9._~+/-]+",
    re.IGNORECASE,
)
_BEARER_SECRET_RE = re.compile(
    r"\b(Bearer\s+)[A-Za-z0-9._-]{10,}",
    re.IGNORECASE,
)
_RAW_API_KEY_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{12,}|\bAIza[A-Za-z0-9_-]{16,}|\bAQ\.[A-Za-z0-9_.-]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9_]{16,}|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{16,}|\bAKIA[0-9A-Z]{16}\b)"
)


def redact_secret_text(text: str) -> str:
    """Redact API keys, query ?key= credentials, and bearer tokens with `[REDACTED]`."""
    if not text:
        return ""
    s = _SECRET_QUERY_RE.sub(r"\1[REDACTED]", text)
    for pat in _SECRET_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    return s


def redact_secrets(text: str) -> str:
    """Redact proxy URLs, env assignments, bearer headers, and API keys with `REDACTED`."""
    if not text:
        return ""
    out = _URL_TOKEN_RE.sub(r"\1REDACTED", text)
    out = _SECRET_ENV_RE.sub(r"\1=REDACTED", out)
    out = _BEARER_SECRET_RE.sub(r"\1REDACTED", out)
    out = _RAW_API_KEY_RE.sub("REDACTED", out)
    return out


def redact_all_text(text: str) -> str:
    """Apply both `redact_secret_text` and `redact_secrets` sequentially."""
    return redact_secrets(redact_secret_text(text or ""))
