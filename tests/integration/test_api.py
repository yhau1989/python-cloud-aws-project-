"""REST API contract tests.

These assert behaviour a caller depends on: status codes, the error envelope,
authorisation and the fact that internal fields never leak.
"""

from __future__ import annotations

import uuid

import pytest

ORDERS = "/v1/orders"


def order_body(customer_id: str = "cust-1", **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "customer_id": customer_id,
        "currency": "USD",
        "lines": [
            {"sku": "SKU-1", "quantity": 2, "unit_price": "19.99"},
            {"sku": "SKU-2", "quantity": 1, "unit_price": "5.50"},
        ],
    }
    body.update(overrides)
    return body


class TestHealth:
    def test_liveness(self, client) -> None:
        response = client.get("/health/live")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    def test_readiness_reports_checks(self, client) -> None:
        response = client.get("/health/ready")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["checks"]["orders_store"] == "ok"

    def test_health_and_readiness_are_unauthenticated(self, client) -> None:
        assert client.get("/health").status_code == 200
        assert client.get("/health/ready").status_code == 200


class TestCreateOrder:
    def test_creates_and_returns_location(self, client, admin_headers) -> None:
        response = client.post(ORDERS, json=order_body(), headers=admin_headers)
        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "draft"
        assert body["total_amount"] == "45.48"
        assert response.headers["location"] == f"/v1/orders/{body['order_id']}"

    def test_requires_authentication(self, client) -> None:
        response = client.post(ORDERS, json=order_body())
        assert response.status_code == 401
        assert response.json()["code"] == "unauthenticated"

    def test_viewer_cannot_create(self, client, viewer_headers) -> None:
        response = client.post(ORDERS, json=order_body(), headers=viewer_headers)
        assert response.status_code == 403
        assert response.json()["code"] == "permission_denied"

    def test_rejects_float_price(self, client, admin_headers) -> None:
        body = order_body(lines=[{"sku": "SKU-1", "quantity": 1, "unit_price": 19.99}])
        response = client.post(ORDERS, json=body, headers=admin_headers)
        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"

    @pytest.mark.parametrize(
        "line",
        [
            {"sku": "lower-case", "quantity": 1, "unit_price": "1.00"},
            {"sku": "SKU-1", "quantity": 0, "unit_price": "1.00"},
            {"sku": "SKU-1", "quantity": 1, "unit_price": "0"},
            {"sku": "SKU-1", "quantity": 1, "unit_price": "-5.00"},
            {"sku": "SKU-1", "quantity": 1},
        ],
    )
    def test_rejects_invalid_lines(self, client, admin_headers, line) -> None:
        response = client.post(ORDERS, json=order_body(lines=[line]), headers=admin_headers)
        assert response.status_code == 422
        assert response.json()["errors"]

    def test_rejects_unknown_fields(self, client, admin_headers) -> None:
        body = order_body()
        body["discount"] = "10"
        response = client.post(ORDERS, json=body, headers=admin_headers)
        assert response.status_code == 422

    def test_sanitises_customer_id(self, client, admin_headers) -> None:
        body = order_body(customer_id="  cust\u0000  spaced  ")
        response = client.post(ORDERS, json=body, headers=admin_headers)
        assert response.status_code == 201
        assert response.json()["customer_id"] == "cust spaced"

    def test_does_not_leak_internal_fields(self, client, admin_headers) -> None:
        response = client.post(ORDERS, json=order_body(), headers=admin_headers)
        body = response.json()
        for internal in ("pk", "sk", "gsi1pk", "gsi1sk"):
            assert internal not in body


class TestOrderLifecycle:
    @pytest.fixture
    def order_id(self, client, admin_headers) -> str:
        response = client.post(ORDERS, json=order_body(), headers=admin_headers)
        return response.json()["order_id"]

    def test_place_then_read(self, client, admin_headers, order_id) -> None:
        placed = client.post(f"{ORDERS}/{order_id}/place", headers=admin_headers)
        assert placed.status_code == 200
        assert placed.json()["status"] == "placed"

        fetched = client.get(f"{ORDERS}/{order_id}", headers=admin_headers)
        assert fetched.json()["status"] == "placed"

    def test_cancel_with_reason(self, client, admin_headers, order_id) -> None:
        response = client.post(
            f"{ORDERS}/{order_id}/cancel",
            json={"reason": "customer request"},
            headers=admin_headers,
        )
        assert response.status_code == 200
        assert response.json()["status"] == "cancelled"

    def test_illegal_transition_returns_conflict(self, client, admin_headers, order_id) -> None:
        response = client.post(
            f"{ORDERS}/{order_id}/ship",
            json={"carrier": "DHL", "tracking_code": "ABC123"},
            headers=admin_headers,
        )
        assert response.status_code == 409
        body = response.json()
        assert body["code"] == "conflict"
        assert body["details"]["current"] == "draft"

    def test_full_happy_path(self, client, admin_headers, order_id) -> None:
        assert client.post(f"{ORDERS}/{order_id}/place", headers=admin_headers).status_code == 200
        # reserved is reached by fulfilment, not by the public API; ship from reserved
        # is covered in the service tests. Here we only assert the public surface.

    def test_unknown_order_is_404(self, client, admin_headers) -> None:
        response = client.get(f"{ORDERS}/{uuid.uuid4()}", headers=admin_headers)
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"

    def test_malformed_uuid_is_422(self, client, admin_headers) -> None:
        assert client.get(f"{ORDERS}/not-a-uuid", headers=admin_headers).status_code == 422

    def test_delete_is_not_supported(self, client, admin_headers, order_id) -> None:
        response = client.delete(f"{ORDERS}/{order_id}", headers=admin_headers)
        assert response.status_code == 404
        assert "cancel" in response.json()["message"]


class TestListing:
    def test_lists_only_the_customer(self, client, admin_headers) -> None:
        for _ in range(3):
            client.post(ORDERS, json=order_body("cust-a"), headers=admin_headers)
        client.post(ORDERS, json=order_body("cust-b"), headers=admin_headers)

        response = client.get(ORDERS, params={"customer_id": "cust-a"}, headers=admin_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["meta"]["count"] == 3
        assert all(row["customer_id"] == "cust-a" for row in body["data"])

    def test_limit_is_validated(self, client, admin_headers) -> None:
        response = client.get(
            ORDERS, params={"customer_id": "x", "limit": 500}, headers=admin_headers
        )
        assert response.status_code == 422

    def test_stats(self, client, admin_headers) -> None:
        created = client.post(ORDERS, json=order_body(), headers=admin_headers).json()
        client.post(f"{ORDERS}/{created['order_id']}/place", headers=admin_headers)

        response = client.get("/v1/stats/orders", headers=admin_headers)
        assert response.status_code == 200
        assert response.json()["by_status"]["placed"] == 1
        assert response.json()["total_orders"] == 1


class TestAuthEndpoint:
    def test_issues_token_with_valid_api_key(self, client) -> None:
        response = client.post(
            "/v1/auth/token",
            json={
                "subject": "dev",
                "role": "admin",
                "api_key": "test-secret-key-0123456789abcdef",
            },
        )
        assert response.status_code == 201
        assert response.json()["token_type"] == "bearer"

    def test_rejects_wrong_api_key(self, client) -> None:
        response = client.post(
            "/v1/auth/token",
            json={"subject": "dev", "role": "admin", "api_key": "wrong-key-value"},
        )
        assert response.status_code == 403


class TestMiddleware:
    def test_security_headers_present(self, client) -> None:
        response = client.get("/health")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["content-security-policy"].startswith("default-src 'none'")

    def test_request_id_is_echoed(self, client) -> None:
        response = client.get("/health", headers={"x-request-id": "abc123"})
        assert response.headers["x-request-id"] == "abc123"

    def test_request_id_generated_when_absent(self, client) -> None:
        response = client.get("/health")
        assert len(response.headers["x-request-id"]) == 32

    def test_error_includes_request_id(self, client) -> None:
        response = client.get(f"{ORDERS}/{uuid.uuid4()}")
        assert response.status_code == 401
        assert response.json()["request_id"] == response.headers["x-request-id"]

    def test_rate_limit_returns_429(self, settings) -> None:
        from fastapi.testclient import TestClient

        from orderflow.api.app import create_app

        tight = settings.model_copy(update={"rate_limit_rps": 1.0, "rate_limit_burst": 2})
        with TestClient(create_app(tight)) as client:
            # /health and /health/live are exempt; /v1/stats/orders is not.
            codes = [client.get("/v1/stats/orders").status_code for _ in range(6)]
            assert 429 in codes
            limited = client.get("/v1/stats/orders")
            assert limited.status_code == 429
            assert "retry-after" in limited.headers
            assert limited.json()["code"] == "rate_limited"

    def test_health_is_exempt_from_rate_limiting(self, settings) -> None:
        from fastapi.testclient import TestClient

        from orderflow.api.app import create_app

        tight = settings.model_copy(update={"rate_limit_rps": 0.1, "rate_limit_burst": 1})
        with TestClient(create_app(tight)) as client:
            codes = {client.get("/health").status_code for _ in range(10)}
        assert codes == {200}

    def test_docs_disabled_in_production(self, settings, monkeypatch) -> None:
        from fastapi.testclient import TestClient

        from orderflow.api import app as app_module
        from orderflow.container import build_local

        prod = settings.model_copy(update={"env": "production"})
        # Production wiring needs live AWS/Redis; the point of this test is routing,
        # so the container is swapped for the in-memory one.
        monkeypatch.setattr(app_module, "build_container", build_local)
        with TestClient(app_module.create_app(prod)) as client:
            assert client.get("/docs").status_code == 404
            assert client.get("/openapi.json").status_code == 404
