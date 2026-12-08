"""Local/dev token minting.

In production this route is not mounted: tokens are issued by the identity
provider and the API only verifies them. It exists so the OpenAPI docs are
usable without a full IdP running on a laptop.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, status
from pydantic import BaseModel, Field

from orderflow.api.deps import ContainerDep
from orderflow.domain.enums import Role
from orderflow.domain.errors import PermissionDenied

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class TokenRequest(BaseModel):
    subject: Annotated[str, Field(min_length=1, max_length=128)]
    role: Role
    api_key: Annotated[str, Field(min_length=8)]


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


@router.post("/token", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
def issue_token(payload: TokenRequest, container: ContainerDep) -> TokenResponse:
    settings = container.settings
    if settings.is_production:
        raise PermissionDenied("token minting is disabled in production")
    if payload.api_key != settings.jwt_secret:
        raise PermissionDenied("invalid api key")
    token = container.tokens.issue(payload.subject, payload.role)
    return TokenResponse(access_token=token, expires_in=settings.jwt_ttl_seconds)
