"""
config.py - Centralized settings via pydantic-settings.
Validates required env vars at startup; production validator enforces JWT_SECRET.
"""

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Required
    database_url: str
    jwt_secret: str

    # Optional with defaults
    env: str = "dev"
    allowed_origins: str = "http://localhost:3000"
    cache_ttl: int = 60
    redis_url: str | None = None
    queue_name: str = "apify:dataset:jobs"
    apify_token: str | None = None
    apify_webhook_token: str = "change-me"
    gemini_api_key: str | None = None
    jwt_expires_min: int = 120
    db_connect_timeout: int = 10
    db_pool_min: int = 2
    db_pool_max: int = 20
    health_require_seeded: str = "1"
    ai_in_pipeline: str = "true"

    # AI (Gemini) and crawler/worker
    gemini_model: str = "gemini-2.5-flash"
    ai_timeout_s: int = 20
    ai_sleep_sec: float = 1.0
    ai_batch_size: int = 10
    ai_step2_sleep_sec: float | None = None
    ai_step3_sleep_sec: float | None = None
    ai_max_retries: int = 2
    queue_worker_timeout: int = 30
    queue_worker_retry_sleep: int = 5
    queue_worker_max_retries: int = 3
    crawl_last_success_ttl_days: int = 7
    link_check_timeout: float = 6.0
    link_check_batch: int = 300

    @model_validator(mode="after")
    def production_secrets(self):
        if self.env != "production":
            return self
        secret = (self.jwt_secret or "").strip()
        if not secret or secret in ("change_me", "change-me"):
            raise ValueError("JWT_SECRET must be set and must not be default in production")
        if self.jwt_expires_min > 1440:
            raise ValueError("JWT_EXPIRES_MIN must not exceed 1440 (24h) in production; use 60-120 for security")
        return self

    @property
    def allowed_origins_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()] or ["http://localhost:3000"]

    @property
    def ai_step2_sleep_sec_resolved(self) -> float:
        return self.ai_step2_sleep_sec if self.ai_step2_sleep_sec is not None else self.ai_sleep_sec

    @property
    def ai_step3_sleep_sec_resolved(self) -> float:
        return self.ai_step3_sleep_sec if self.ai_step3_sleep_sec is not None else self.ai_sleep_sec


def get_settings() -> Settings:
    return Settings()


settings = get_settings()
