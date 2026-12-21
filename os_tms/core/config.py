import os

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = Field(default="development", validation_alias="APP_ENV")
    database_url: str = Field(validation_alias="TMS_DATABASE_URL")
    db_init_max_retries: int = Field(default=5, ge=1, validation_alias="DB_INIT_MAX_RETRIES")
    db_init_retry_delay_seconds: float = Field(
        default=2.0, ge=0.0, validation_alias="DB_INIT_RETRY_DELAY_SECONDS"
    )
    db_pool_recycle_seconds: int = Field(
        default=300, ge=1, validation_alias="DB_POOL_RECYCLE_SECONDS"
    )
    allowed_origins: str = Field(default="", validation_alias="ALLOWED_ORIGINS")

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        extra="ignore",
        validate_default=True,
        hide_input_in_errors=True,
    )

    @field_validator("app_env")
    @classmethod
    def validate_app_env(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"development", "test", "production"}:
            raise ValueError("APP_ENV must be development, test, or production.")
        return normalized

    @field_validator("database_url", mode="before")
    @classmethod
    def validate_tms_database_url(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("TMS_DATABASE_URL must be configured; no fallback database is used.")
        value = value.strip()
        if os.getenv("APP_ENV", "").strip().lower() == "production" and value.startswith("sqlite"):
            raise ValueError("Production requires a configured remote database, not SQLite.")
        if value.startswith("postgres://"):
            return value.replace("postgres://", "postgresql://", 1)
        return value


settings = Settings()
