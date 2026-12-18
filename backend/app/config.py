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

    # Feishu integration (credentials follow the same Feishu Open API app model as the local bitable skill).
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_api_base: str = "https://open.feishu.cn"
    feishu_timeout_seconds: float = 10.0

    # Feishu Bitable sink: every qualifying event becomes one row in ModelGuard's own alert ledger table.
    feishu_bitable_enabled: bool = True
    feishu_bitable_app_token: str = ""
    feishu_bitable_table_id: str = ""
    feishu_bitable_table_name: str = "ModelGuard 告警与事件台账"
    feishu_bitable_auto_provision: bool = True
    feishu_bitable_event_types: str = "trace.error,security.*"
    feishu_bitable_min_severity: str = "high"

    # Feishu Sheets sink (spreadsheet token from a wiki node of type "sheet").
    # When both a sheet token and a Bitable are configured, the sheet takes precedence.
    feishu_sheet_enabled: bool = True
    feishu_sheet_token: str = ""
    feishu_sheet_name: str = "ModelGuard 告警台账"
    feishu_sheet_event_types: str = "trace.error,security.*"
    feishu_sheet_min_severity: str = "high"

    # Public console URL used to build deep links in cards and ledger rows.
    public_base_url: str = ""

    # Event dispatcher (outbox worker).
    notification_worker_enabled: bool = True
    notification_worker_interval_seconds: float = 5.0
    notification_batch_size: int = 50
    notification_max_attempts: int = 3
    notification_retry_seconds: float = 30.0

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'modelguard.db').as_posix()}"

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def feishu_credentials_ready(self) -> bool:
        return bool(self.feishu_app_id.strip() and self.feishu_app_secret.strip())

    @property
    def bitable_configured(self) -> bool:
        return bool(
            self.feishu_bitable_enabled
            and self.feishu_credentials_ready
            and self.feishu_bitable_app_token.strip()
            and (self.feishu_bitable_table_id.strip() or self.feishu_bitable_table_name.strip())
        )

    @property
    def bitable_event_pattern_list(self) -> list[str]:
        return [item.strip() for item in self.feishu_bitable_event_types.split(",") if item.strip()]

    @property
    def sheet_configured(self) -> bool:
        return bool(
            self.feishu_sheet_enabled
            and self.feishu_credentials_ready
            and self.feishu_sheet_token.strip()
            and self.feishu_sheet_name.strip()
        )

    @property
    def sheet_event_pattern_list(self) -> list[str]:
        return [item.strip() for item in self.feishu_sheet_event_types.split(",") if item.strip()]

    @property
    def ledger_target(self) -> str | None:
        if self.sheet_configured:
            return "sheet"
        if self.bitable_configured:
            return "bitable"
        return None

    @property
    def ledger_configured(self) -> bool:
        return self.ledger_target is not None

    @property
    def ledger_event_patterns(self) -> list[str]:
        if self.ledger_target == "sheet":
            return self.sheet_event_pattern_list
        return self.bitable_event_pattern_list

    @property
    def ledger_min_severity(self) -> str:
        if self.ledger_target == "sheet":
            return self.feishu_sheet_min_severity
        return self.feishu_bitable_min_severity

    @property
    def ledger_container_id(self) -> str:
        if self.ledger_target == "sheet":
            return self.feishu_sheet_token.strip()
        return self.feishu_bitable_table_id.strip()

    @property
    def public_url(self) -> str:
        return self.public_base_url.rstrip("/")


@lru_cache
def get_settings() -> Settings:
    return Settings()
