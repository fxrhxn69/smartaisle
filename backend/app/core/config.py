"""Environment-based configuration. No secrets in code: every secret comes from env / secret store."""

from __future__ import annotations

import base64
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SA_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    app_name: str = "SmartAisle API"

    # Runtime DB connection MUST use the non-privileged app role (RLS enforced).
    database_url: str = "postgresql://sa_app@localhost:5432/smartaisle"
    db_pool_min: int = 1
    db_pool_max: int = 10
    redis_url: str = "redis://localhost:6379/0"

    # Secrets
    jwt_secret: SecretStr = Field(default=SecretStr(""))
    # Comma-separated key ring "kid:base64(32 bytes)"; the FIRST key encrypts, all keys decrypt.
    field_keys: SecretStr = Field(default=SecretStr(""))
    hmac_pepper: SecretStr = Field(default=SecretStr(""))

    jwt_issuer: str = "smartaisle"
    jwt_audience: str = "smartaisle-api"
    access_ttl_s: int = 15 * 60
    shopper_refresh_ttl_s: int = 30 * 24 * 3600
    staff_refresh_ttl_s: int = 12 * 3600

    # OTP / brute-force policy
    otp_ttl_s: int = 300
    otp_length: int = 6
    otp_max_attempts: int = 5
    otp_resend_interval_s: int = 60
    otp_per_phone_per_hour: int = 5
    otp_per_ip_per_hour: int = 20
    otp_per_device_per_hour: int = 10
    otp_lockout_s: int = 15 * 60
    staff_max_failed_logins: int = 5
    staff_lockout_s: int = 15 * 60

    sms_provider: Literal["console"] = "console"
    default_phone_region: str = "BD"
    cors_origins: list[str] = Field(default_factory=list)
    max_csv_import_bytes: int = 5 * 1024 * 1024

    # AI assistant. The Anthropic key comes from SA_ANTHROPIC_API_KEY, or the SDK's own
    # ANTHROPIC_API_KEY / `ant auth login` profile when unset.
    ai_provider: Literal["anthropic", "none"] = "anthropic"
    anthropic_api_key: SecretStr | None = None
    ai_model: str = "claude-opus-5-5"
    ai_effort: Literal["low", "medium", "high"] = "medium"
    ai_max_tokens: int = 16000          # thinking counts toward this, so leave headroom
    ai_max_iterations: int = 8          # model calls per shopper message
    ai_request_timeout_s: float = 90.0
    ai_refusal_fallbacks: bool = True   # server-side fallback model on a safety-classifier decline
    ai_messages_per_hour: int = 30      # per shopper / staff user
    ai_turns_per_session: int = 25
    embedding_provider: Literal["hashing", "fastembed"] = "hashing"
    embedding_model_name: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

    @field_validator("jwt_secret", "hmac_pepper")
    @classmethod
    def _min_secret_len(cls, v: SecretStr) -> SecretStr:
        if len(v.get_secret_value()) < 32:
            raise ValueError("must be at least 32 characters (set via environment)")
        return v

    @field_validator("field_keys")
    @classmethod
    def _valid_keyring(cls, v: SecretStr) -> SecretStr:
        raw = v.get_secret_value()
        if not raw:
            raise ValueError("SA_FIELD_KEYS is required")
        for part in raw.split(","):
            kid, _, b64 = part.partition(":")
            if not kid or len(base64.b64decode(b64)) != 32:
                raise ValueError("each field key must be 'kid:base64(32 bytes)'")
        return v

    @model_validator(mode="after")
    def _prod_guards(self) -> Settings:
        if self.env == "prod" and self.sms_provider == "console":
            raise ValueError("console SMS provider is not allowed in prod")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
