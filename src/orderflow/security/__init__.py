"""Small security helpers shared by the REST and gRPC layers."""

from __future__ import annotations

import hashlib
import re
import unicodedata

from orderflow.domain.errors import ValidationError

SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "x-api-key", "proxy-authorization"})
_TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9._\-]{16,4096}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def redact(headers: dict[str, str]) -> dict[str, str]:
    return {
        key: ("***" if key.lower() in SENSITIVE_HEADERS else value)
        for key, value in headers.items()
    }


def scrub_log(value: str, max_len: int = 512) -> str:
    """Strip control characters before a value reaches a log line."""
    cleaned = _CONTROL_CHARS.sub("", value)
    return cleaned[:max_len]


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def bearer_token(header: str | None) -> str:
    if not header:
        raise ValidationError("authorization header is required")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise ValidationError("authorization header must be 'Bearer <token>'")
    token = token.strip()
    if not _TOKEN_SHAPE.match(token):
        raise ValidationError("malformed bearer token")
    return token


def normalise_text(value: str, *, max_len: int = 200) -> str:
    """NFKC normalise, drop control chars and collapse whitespace.

    Prevents homoglyph/RTL-override tricks in customer-supplied strings that end
    up rendered in dashboards (an accessibility/security overlap).
    """
    normalised = unicodedata.normalize("NFKC", value)
    normalised = _CONTROL_CHARS.sub("", normalised)
    normalised = " ".join(normalised.split())
    if len(normalised) > max_len:
        raise ValidationError(f"value exceeds {max_len} characters")
    return normalised
