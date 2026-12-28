"""Environment configuration shared by the application and Alembic."""

from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

BACKEND_ROOT = Path(__file__).resolve().parents[2]


class CorsSettings(BaseSettings):
    """Browser origins allowed to call the API, configured as a JSON array."""

    model_config = SettingsConfigDict(
        env_file=BACKEND_ROOT / '.env', env_file_encoding='utf-8',
        env_ignore_empty=True, extra='ignore', hide_input_in_errors=True,
    )
    cors_allowed_origins: list[str] = Field(default_factory=lambda: [
        'http://localhost:5173', 'http://127.0.0.1:5173',
    ])

    @field_validator('cors_allowed_origins')
    @classmethod
    def validate_origins(cls, values: list[str]) -> list[str]:
        from urllib.parse import urlsplit
        origins = []
        for value in values:
            origin = value.strip().rstrip('/')
            parsed = urlsplit(origin)
            if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                    or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
                    or '*' in origin):
                raise ValueError('Use complete HTTP or HTTPS origins without paths or wildcards')
            origins.append(origin)
        return origins


def parse_database_url(value: str) -> URL:
    try:
        url = make_url(value)
    except ArgumentError:
        raise ValueError("Use a valid PostgreSQL connection URL") from None
    if url.drivername not in {"postgresql", "postgresql+psycopg"}:
        raise ValueError("Use PostgreSQL with the psycopg driver")
    if not url.host or not url.database or not url.username:
        raise ValueError("The PostgreSQL URL requires a host, database and username")
    # All connections use Psycopg 3, including plain postgresql:// URLs.
    return url.set(drivername="postgresql+psycopg")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_ROOT / ".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = Field(default="KNL Consumable ERP", min_length=1)
    app_env: Literal["local", "test", "staging", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    database_url: SecretStr
    db_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)
    db_pool_mode: Literal['auto', 'session', 'transaction'] = 'auto'
    # Per worker: keep the hosted PostgreSQL connection budget bounded.
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_pool_timeout_seconds: int = Field(default=10, ge=1, le=60)
    db_pool_recycle_seconds: int = Field(default=1800, ge=60, le=86400)
    db_warmup_on_startup: bool = True
    http_slow_request_ms: int = Field(default=1000, ge=1, le=60000)
    inventory_import_enabled: bool = False
    projection_import_enabled: bool = False
    treat_missing_stock_as_zero: bool = True
    # Schema-only Alembic operations do not need the application's signing key.
    auth_secret_key: SecretStr | None = None
    auth_access_token_expire_minutes: int = Field(default=15, ge=1, le=60)
    auth_token_issuer: str = Field(default="kn-consumable-erp", min_length=1)
    auth_token_audience: str = Field(default="kn-consumable-web", min_length=1)
    super_admin_username: str | None = Field(default=None, min_length=3, max_length=128)
    super_admin_password: SecretStr | None = Field(default=None, min_length=8, max_length=1024)
    plant_permission_ids: dict[int, UUID] = Field(default_factory=dict)

    @field_validator("plant_permission_ids")
    @classmethod
    def validate_plant_ids(cls, value: dict[int, UUID]) -> dict[int, UUID]:
        if set(value) - set(range(1, 6)) or len(set(value.values())) != len(value):
            raise ValueError("Map distinct plant UUIDs to slots 1 through 5")
        return value

    @field_validator("auth_secret_key")
    @classmethod
    def validate_auth_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            secret = value.get_secret_value()
            if len(secret.encode("utf-8")) < 32 or not secret.strip():
                raise ValueError("Use an operator-generated signing secret of at least 32 UTF-8 bytes")
        return value

    def signing_key(self) -> str:
        if self.auth_secret_key is None:
            raise RuntimeError("Invalid backend settings: auth_secret_key")
        return self.auth_secret_key.get_secret_value()

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        parse_database_url(value.get_secret_value())
        return value

    @property
    def sqlalchemy_url(self) -> URL:
        return parse_database_url(self.database_url.get_secret_value())

    @property
    def alembic_sqlalchemy_url(self) -> URL:
        url = self.sqlalchemy_url
        if url.port == 6543:
            return url.set(port=5432)
        return url


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        fields = sorted({str(error["loc"][0]) for error in exc.errors()})
        raise RuntimeError("Invalid backend settings: " + ", ".join(fields)) from None
