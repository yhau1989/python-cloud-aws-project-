"""Security tests: token handling, RBAC, log hygiene, input normalisation."""

from __future__ import annotations

import time

import jwt
import pytest

from orderflow.domain.enums import Role
from orderflow.domain.errors import AuthError, PermissionDenied, ValidationError
from orderflow.security import (
    bearer_token,
    normalise_text,
    redact,
    scrub_log,
)
from orderflow.security.tokens import ROLE_PERMISSIONS, TokenService

SECRET = "unit-test-secret-0123456789abcdef"


@pytest.fixture
def tokens() -> TokenService:
    return TokenService(SECRET, issuer="orderflow", audience="orderflow-api", ttl_seconds=60)


class TestTokenService:
    def test_round_trip(self, tokens: TokenService) -> None:
        principal = tokens.verify(tokens.issue("user-1", Role.OPERATOR))
        assert principal.subject == "user-1"
        assert principal.role is Role.OPERATOR
        assert principal.can("orders:write")
        assert not principal.can("orders:admin")

    def test_viewer_cannot_write(self, tokens: TokenService) -> None:
        principal = tokens.verify(tokens.issue("user-2", Role.VIEWER))
        with pytest.raises(PermissionDenied):
            principal.require("orders:write")

    def test_expired_token_rejected(self) -> None:
        short = TokenService(SECRET, ttl_seconds=1, clock=lambda: time.time() - 10)
        token = short.issue("user-1", Role.VIEWER)
        with pytest.raises(AuthError):
            TokenService(SECRET).verify(token)

    def test_wrong_audience_rejected(self, tokens: TokenService) -> None:
        token = tokens.issue("user-1", Role.VIEWER)
        other = TokenService(SECRET, audience="some-other-api")
        with pytest.raises(AuthError):
            other.verify(token)

    def test_wrong_issuer_rejected(self, tokens: TokenService) -> None:
        token = tokens.issue("user-1", Role.VIEWER)
        other = TokenService(SECRET, issuer="another-issuer")
        with pytest.raises(AuthError):
            other.verify(token)

    def test_tampered_signature_rejected(self, tokens: TokenService) -> None:
        token = tokens.issue("user-1", Role.VIEWER)
        forged = token[:-3] + ("abc" if not token.endswith("abc") else "xyz")
        with pytest.raises(AuthError):
            tokens.verify(forged)

    def test_none_algorithm_rejected(self, tokens: TokenService) -> None:
        claims = {
            "sub": "attacker",
            "role": "admin",
            "aud": "orderflow-api",
            "iss": "orderflow",
            "iat": int(time.time()),
            "exp": int(time.time()) + 60,
            "scope": "orders:admin",
        }
        unsigned = jwt.encode(claims, key="", algorithm="none")
        with pytest.raises(AuthError):
            tokens.verify(unsigned)

    def test_scope_escalation_rejected(self, tokens: TokenService) -> None:
        claims = {
            "sub": "user-1",
            "role": "viewer",
            "scope": "orders:read orders:admin",
            "aud": "orderflow-api",
            "iss": "orderflow",
            "iat": int(time.time()),
            "exp": int(time.time()) + 60,
        }
        forged = jwt.encode(claims, SECRET, algorithm="HS256")
        with pytest.raises(AuthError):
            tokens.verify(forged)

    def test_missing_required_claim_rejected(self, tokens: TokenService) -> None:
        claims = {"sub": "u", "role": "viewer", "aud": "orderflow-api", "iss": "orderflow"}
        token = jwt.encode(claims, SECRET, algorithm="HS256")
        with pytest.raises(AuthError):
            tokens.verify(token)

    def test_empty_token(self, tokens: TokenService) -> None:
        with pytest.raises(AuthError):
            tokens.verify("")

    def test_short_secret_refused(self) -> None:
        with pytest.raises(ValueError):
            TokenService("short")

    def test_role_permissions_are_disjoint_by_privilege(self) -> None:
        assert ROLE_PERMISSIONS[Role.VIEWER] < ROLE_PERMISSIONS[Role.OPERATOR]
        assert ROLE_PERMISSIONS[Role.OPERATOR] < ROLE_PERMISSIONS[Role.ADMIN]


class TestHeaderParsing:
    @pytest.mark.parametrize(
        "header",
        ["Bearer abcdefghijklmnop", "bearer abcdefghijklmnop", "BEARER abcdefghijklmnop"],
    )
    def test_accepts_case_insensitive_scheme(self, header: str) -> None:
        assert bearer_token(header) == "abcdefghijklmnop"

    @pytest.mark.parametrize(
        "header",
        [None, "", "Basic abcdefghijklmnop", "Bearer", "Bearer short", "Bearer has spaces here"],
    )
    def test_rejects_malformed(self, header: str | None) -> None:
        with pytest.raises(ValidationError):
            bearer_token(header)


class TestLogHygiene:
    def test_redacts_sensitive_headers(self) -> None:
        redacted = redact({"Authorization": "Bearer secret", "Content-Type": "application/json"})
        assert redacted["Authorization"] == "***"
        assert redacted["Content-Type"] == "application/json"

    def test_scrub_strips_control_characters(self) -> None:
        # Log injection attempt: newline + fake log level.
        assert "\n" not in scrub_log("INFO ok\nERROR forged")
        assert scrub_log("x" * 1000, max_len=10) == "x" * 10

    def test_normalise_collapses_whitespace_and_control_chars(self) -> None:
        assert normalise_text("  hello \t world  ") == "hello world"
        assert normalise_text("bad\x00value") == "badvalue"

    def test_normalise_rejects_overlong(self) -> None:
        with pytest.raises(ValidationError):
            normalise_text("a" * 300, max_len=200)

    def test_normalise_applies_nfkc(self) -> None:
        # Fullwidth latin normalises to ASCII, defeating homoglyph-based duplicates.
        assert normalise_text("Ｃｕｓｔｏｍｅｒ") == "Customer"
