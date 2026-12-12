"""A small built-in redactor so the ledger never stores obvious secrets.

Free-text fields (job names, notes, refs) get secret-looking substrings replaced with
``[redacted]``. Id fields (row_id, session, parent, moment_id) are different: replacing an
id with ``[redacted]`` would merge unrelated sessions into one, so an id that would be
redacted is replaced as a whole by a stable hash instead. The same input always gives the
same hash, so parent/child links survive.

This is a safety net for honest mistakes, not a guarantee. It catches the common shapes
(provider API keys, bearer tokens, JWTs, private key blocks, long random strings); it
cannot know about every secret format.

The trade-off, on purpose: a bare run of hex or of lower-case letters and digits (a git
sha, a UUID, a session id) is left alone, because those are everywhere in usage data and
look exactly like an unprefixed hex API key or a 40-hex token. Such secrets pass. In the
other direction, a long mixed-case run with digits in free text (a job name like
"Refactor-AuthMiddleware2-Cleanup") is redacted even though it is harmless.
"""

from __future__ import annotations

import hashlib
import re

REDACTED = "[redacted]"

_PATTERNS = [
    # PEM private key blocks, including multi-line ones.
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
               re.DOTALL),
    # "Bearer <token>" and "Authorization: <scheme> <token>".
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\bauthorization\s*[:=]\s*\S+(?:\s+\S+)?"),
    # Well-known key prefixes.
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    # JSON Web Tokens.
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    # key=value pairs whose key names a secret.
    re.compile(r"(?i)\b(?:api[_-]?key|secret|password|passwd|token|access[_-]?key)\s*[:=]\s*\S+"),
]

# A long opaque run of base62-ish characters that mixes upper case, lower case and digits
# reads like a random token. Hex strings (git shas) and UUIDs are lower case only, so
# they are left alone.
_OPAQUE = re.compile(r"[A-Za-z0-9_+/=-]{32,}")


def _looks_random(s: str) -> bool:
    return (any(c.isupper() for c in s) and any(c.islower() for c in s)
            and any(c.isdigit() for c in s))


def redact_text(text: str, opaque: bool = True) -> str:
    """``text`` with secret-looking substrings replaced by ``[redacted]``. ``opaque=False``
    applies only the explicit shapes (prefixes, bearer, JWT, PEM, key=value), not the
    long mixed-case heuristic; use it for names such as model ids."""
    if not text:
        return text
    out = text
    for pattern in _PATTERNS:
        out = pattern.sub(REDACTED, out)
    if not opaque:
        return out
    return _OPAQUE.sub(lambda m: REDACTED if _looks_random(m.group(0)) else m.group(0), out)


def would_redact(text: str) -> bool:
    return bool(text) and redact_text(text) != text


def stable_id(value: str) -> str:
    """A short, stable stand-in for an id that looks like a secret."""
    return "h-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def safe_id(value: str) -> str:
    """``value`` unchanged, or its stable hash when the redactor would touch it."""
    return stable_id(value) if would_redact(value) else value
