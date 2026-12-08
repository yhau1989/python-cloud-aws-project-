from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

os.environ.setdefault("ORDERFLOW_JWT_SECRET", "test-secret-key-0123456789abcdef")
os.environ.setdefault("ORDERFLOW_ENV", "test")

from orderflow.config import Settings, reset_settings_cache
from orderflow.storage.memory import (
    InMemoryCache,
    InMemoryOrderRepository,
    InMemoryStatsRepository,
)


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest.fixture
def settings() -> Settings:
    return Settings(  # type: ignore[call-arg]
        env="test",
        jwt_secret="test-secret-key-0123456789abcdef",
        rate_limit_rps=1000.0,
        rate_limit_burst=1000,
    )


@pytest.fixture
def repo() -> InMemoryOrderRepository:
    return InMemoryOrderRepository()


@pytest.fixture
def cache() -> InMemoryCache:
    return InMemoryCache()


@pytest.fixture
def stats() -> InMemoryStatsRepository:
    return InMemoryStatsRepository()


@pytest.fixture
def client(settings: Settings):
    from fastapi.testclient import TestClient

    from orderflow.api.app import create_app

    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def admin_headers(settings: Settings, client) -> dict[str, str]:
    token = client.app.state.container.tokens.issue("tester", "admin")  # type: ignore[union-attr]
    return {"authorization": f"Bearer {token}"}


@pytest.fixture
def viewer_headers(settings: Settings, client) -> dict[str, str]:
    token = client.app.state.container.tokens.issue("viewer", "viewer")  # type: ignore[union-attr]
    return {"authorization": f"Bearer {token}"}
