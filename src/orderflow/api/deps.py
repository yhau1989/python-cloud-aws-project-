"""FastAPI dependencies."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, Request

from orderflow.container import Container
from orderflow.domain.errors import AuthError, ValidationError
from orderflow.security import bearer_token
from orderflow.security.tokens import Principal


def get_container(request: Request) -> Container:
    container: Container | None = getattr(request.app.state, "container", None)
    if container is None:  # pragma: no cover - wiring bug, not a runtime path
        raise RuntimeError("container not attached to app state")
    return container


ContainerDep = Annotated[Container, Depends(get_container)]


def get_principal(request: Request, container: ContainerDep) -> Principal:
    header = request.headers.get("authorization")
    try:
        token = bearer_token(header)
    except ValidationError as exc:
        raise AuthError("malformed authorization header") from exc
    principal = container.tokens.verify(token)
    request.state.principal = principal
    return principal


PrincipalDep = Annotated[Principal, Depends(get_principal)]


def requires(permission: str) -> Callable[..., Principal]:
    """Dependency factory: ``Annotated[Principal, Depends(requires("orders:write"))]``."""

    def _checker(principal: PrincipalDep) -> Principal:
        principal.require(permission)
        return principal

    return _checker
