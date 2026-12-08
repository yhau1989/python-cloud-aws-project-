"""JWT issuance and verification.

HS256 with a symmetric secret injected from Secrets Manager. The token carries a
role claim; the API maps role -> permission set. Tokens are short lived and
``aud``/``iss`` are always verified so a token minted for another service is
rejected here.
"""

from __future__ import annotations

import hmac
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import jwt

from orderflow.domain.enums import Role
from orderflow.domain.errors import AuthError, PermissionDenied

ROLE_PERMISSIONS: dict[Role, frozenset[str]] = {
    Role.VIEWER: frozenset({"orders:read"}),
    Role.OPERATOR: frozenset({"orders:read", "orders:write", "orders:transition"}),
    Role.ADMIN: frozenset({"orders:read", "orders:write", "orders:transition", "orders:admin"}),
}

ALGORITHM = "HS256"


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    role: Role
    scopes: frozenset[str]

    def can(self, permission: str) -> bool:
        return permission in self.scopes

    def require(self, permission: str) -> None:
        if not self.can(permission):
            raise PermissionDenied(
                "missing permission", permission=permission, subject=self.subject
            )


class TokenService:
    def __init__(
        self,
        secret: str,
        *,
        issuer: str = "orderflow",
        audience: str = "orderflow-api",
        ttl_seconds: int = 3600,
        clock: Any = time.time,
    ) -> None:
        if len(secret) < 16:
            raise ValueError("jwt secret must be at least 16 characters")
        self._secret = secret
        self._issuer = issuer
        self._audience = audience
        self._ttl = ttl_seconds
        self._clock = clock

    def issue(self, subject: str, role: Role | str, *, extra_scopes: Iterable[str] = ()) -> str:
        if not subject:
            raise ValueError("subject is required")
        role = Role(role)
        now = int(self._clock())
        scopes = sorted(ROLE_PERMISSIONS[role] | set(extra_scopes))
        payload = {
            "sub": subject,
            "role": role.value,
            "scope": " ".join(scopes),
            "iat": now,
            "nbf": now,
            "exp": now + self._ttl,
            "iss": self._issuer,
            "aud": self._audience,
        }
        return jwt.encode(payload, self._secret, algorithm=ALGORITHM)

    def verify(self, token: str) -> Principal:
        if not token:
            raise AuthError("missing bearer token")
        try:
            claims = jwt.decode(
                token,
                self._secret,
                algorithms=[ALGORITHM],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp", "iat", "sub", "aud", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("token expired") from exc
        except jwt.InvalidTokenError as exc:
            raise AuthError("invalid token") from exc

        subject = claims.get("sub")
        if not subject or not isinstance(subject, str):
            raise AuthError("token missing subject")
        try:
            role = Role(claims.get("role", ""))
        except ValueError as exc:
            raise AuthError("token has unknown role") from exc

        stated = frozenset(filter(None, str(claims.get("scope", "")).split(" ")))
        effective = stated & ROLE_PERMISSIONS[role]
        if effective != stated:
            raise AuthError("token requests scopes outside its role")
        return Principal(subject=subject, role=role, scopes=effective)


def constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())
