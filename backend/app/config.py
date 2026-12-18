from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Runtime configuration. Everything can be overridden with MODELGUARD_* env vars."""

    model_config = SettingsConfigDict(
        env_prefix="MODELGUARD_",
        env_file=str(BASE_DIR / ".env"),
        extra="ignore",
    )

    app_name: str = "ModelGuard"
    version: str = "0.1.0"
    data_dir: Path = BASE_DIR / "data"
    database_url: str | None = None
    secret_key: str | None = None
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    allow_anonymous: bool = False
    mock_fallback: bool = True
    retention_days: int = 30
    stale_run_minutes: int = 30
    upstream_timeout_seconds: float = 120.0
    frontend_dist: Path = BASE_DIR.parent / "frontend" / "dist"

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'modelguard.db').as_posix()}"

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
