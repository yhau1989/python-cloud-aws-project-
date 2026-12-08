"""Exception hierarchy.

Every error carries a stable machine-readable ``code`` so that the REST and gRPC
adapters can map it to status codes without string matching.
"""

from __future__ import annotations


class OrderFlowError(Exception):
    code = "internal_error"
    http_status = 500
    grpc_code = "INTERNAL"

    def __init__(self, message: str = "", **details: object) -> None:
        super().__init__(message or self.__class__.__doc__ or self.code)
        self.message = message or self.__class__.__doc__ or self.code
        self.details = details

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class ValidationError(OrderFlowError):
    """Request payload failed validation."""

    code = "validation_error"
    http_status = 422
    grpc_code = "INVALID_ARGUMENT"


class NotFoundError(OrderFlowError):
    """Requested resource does not exist."""

    code = "not_found"
    http_status = 404
    grpc_code = "NOT_FOUND"


class ConflictError(OrderFlowError):
    """Operation conflicts with current resource state."""

    code = "conflict"
    http_status = 409
    grpc_code = "ABORTED"


class AuthError(OrderFlowError):
    """Caller could not be authenticated."""

    code = "unauthenticated"
    http_status = 401
    grpc_code = "UNAUTHENTICATED"


class PermissionDenied(OrderFlowError):
    """Caller is authenticated but lacks the required role."""

    code = "permission_denied"
    http_status = 403
    grpc_code = "PERMISSION_DENIED"


class RateLimited(OrderFlowError):
    """Caller exceeded the configured request budget."""

    code = "rate_limited"
    http_status = 429
    grpc_code = "RESOURCE_EXHAUSTED"

    def __init__(self, retry_after_ms: int) -> None:
        super().__init__("rate limit exceeded", retry_after_ms=retry_after_ms)
        self.retry_after_ms = retry_after_ms


class DependencyError(OrderFlowError):
    """A downstream dependency (DB, cache, broker) is unavailable."""

    code = "dependency_unavailable"
    http_status = 503
    grpc_code = "UNAVAILABLE"
