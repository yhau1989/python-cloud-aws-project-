"""Configuration.

Settings come from environment variables (12-factor). In AWS they are injected by
the ECS task definition from SSM Parameter Store / Secrets Manager; locally from
``.env``. Nothing here has a production-safe default for secrets on purpose.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Env = Literal["local", "test", "staging", "production"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="ORDERFLOW_",
        extra="ignore",
        frozen=True,
    )

    env: Env = "local"
    debug: bool = False

    jwt_secret: str = Field(min_length=16)
    jwt_issuer: str = "orderflow"
    jwt_audience: str = "orderflow-api"
    jwt_ttl_seconds: int = 3600

    rate_limit_rps: float = 50.0
    rate_limit_burst: int = 100

    aws_region: str = "us-east-1"
    dynamo_table: str = "orderflow-orders"
    dynamo_endpoint_url: str | None = None

    db_url: str = "mysql+pymysql://orderflow:orderflow@127.0.0.1:3306/orderflow"
    db_pool_size: int = 5
    db_pool_recycle_seconds: int = 1800

    redis_url: str = "redis://127.0.0.1:6379/0"
    cache_ttl_seconds: int = 60

    ingest_bucket: str = "orderflow-ingest"
    raw_prefix: str = "raw/"
    batch_output_prefix: str = "aggregates/"

    @field_validator("jwt_secret")
    @classmethod
    def _reject_placeholder(cls, value: str) -> str:
        if "change-me" in value and value != "change-me-in-secrets-manager":
            raise ValueError("jwt_secret looks like a placeholder")
        return value

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def docs_enabled(self) -> bool:
        return self.env in {"local", "test", "staging"}


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]


def reset_settings_cache() -> None:
    get_settings.cache_clear()
