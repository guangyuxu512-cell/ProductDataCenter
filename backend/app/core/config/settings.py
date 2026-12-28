from functools import lru_cache
from pathlib import Path
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def precheck_execution_enabled(settings) -> bool:
    return bool(getattr(settings, "worker_precheck_enabled", False) or
                getattr(settings, "native_workstation_precheck_enabled", False))


def direct_precheck_execution_enabled(settings) -> bool:
    return bool(getattr(settings, "direct_worker_precheck_enabled", False) or
                getattr(settings, "native_workstation_precheck_enabled", False))


def _device_ids(value: str) -> set[UUID]:
    if not isinstance(value, str) or len(value) > 20000:
        raise ValueError("invalid workstation devices")
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if len(parts) > 500:
        raise ValueError("too many workstation devices")
    return {UUID(part) for part in parts}


def workstation_device_ids(settings) -> set[UUID]:
    return _device_ids(getattr(settings, "direct_workstation_precheck_devices", ""))


def targeted_device_ids(settings) -> set[UUID]:
    # Being a default executor does not grant or revoke named lookup access.
    return _device_ids(getattr(settings, "direct_workstation_precheck_targeted_devices", ""))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BACKEND_", env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str | None = Field(default=None, repr=False)
    database_url_file: Path | None = None
    api_token: SecretStr | None = None
    api_token_file: Path | None = None
    token_recovery_key: SecretStr | None = None
    token_recovery_key_file: Path | None = None
    rpa_api_token: SecretStr | None = None
    rpa_api_token_file: Path | None = None
    # Separate credential registry on the existing persistent private mount.
    # No DDL is applied to the collector-owned PostgreSQL database.
    scoped_token_store_file: Path | None = None
    # User-configured precheck routing lives on the same private persistent
    # mount as other product-service settings, not in the shared collector DB.
    precheck_group_rules_file: Path | None = None
    # Listing diagnostics are kept apart from product packages and normal prechecks.
    listing_readiness_file: Path | None = None
    # Listing closure is opt-in and has its own private, scoped relay reader.
    listing_closure_file: Path | None = None
    listing_closure_enabled: bool = False
    listing_identity_sync_enabled: bool = False
    listing_ledger_enabled: bool = False
    # Optional UTC epoch. Only plans created on/after cutover get a pending entry before receipts.
    listing_ledger_start_at: int | None = Field(default=None, gt=0)
    listing_ledger_relay_after: int | None = Field(default=None, ge=0)
    # New, independent cutover. Never reuse the closure-event sequence for worker receipts.
    listing_receipts_after: int | None = Field(default=None, ge=0)
    listing_receipts_since: int | None = Field(default=None, gt=0)
    listing_ledger_base_url: str | None = Field(default=None, repr=False)
    listing_ledger_source: str = Field(default="pdc", pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    listing_ledger_token_file: Path | None = Field(default=None, repr=False)
    listing_closure_relay_base_url: str | None = Field(default=None, repr=False)
    listing_closure_library_base_url: str | None = Field(default=None, repr=False)
    listing_closure_reader_token_file: Path | None = Field(default=None, repr=False)
    # Product AI handoffs are service-owned metadata, never part of UU packages.
    ai_workflow_file: Path | None = None
    # Separate service identity. Do not reuse or expand the listing writer.
    ai_ledger_token_file: Path | None = Field(default=None, repr=False)
    # Reporting is opt-in and independent of product/RPA credentials.
    reporting_enabled: bool | None = False
    reporting_base_url: str | None = Field(default=None, repr=False)
    reporting_token_file: Path | None = Field(default=None, repr=False)
    reporting_group_snapshot_enabled: bool | None = False
    data_root: Path = Path("/data")
    # User-uploaded product images live on a persistent NAS mount.  A public
    # URL is configured explicitly; the incoming Host header is never trusted.
    image_storage_dir: Path | None = None
    image_public_base_url: str | None = None
    # Optional private image-only service on NAS. If either setting is present,
    # uploads must use the remote service and never fall back to local storage.
    image_remote_upload_origin: str | None = Field(default=None, repr=False)
    image_remote_upload_token_file: Path | None = Field(default=None, repr=False)
    # Comma-separated former origins for this service's UUID image route.
    # They are rewritten on reads/exports without touching source-platform URLs.
    image_legacy_base_urls: str = ""
    image_upload_max_bytes: int = Field(default=15 * 1024 * 1024, ge=1, le=15 * 1024 * 1024)
    enable_group_writes: bool = False
    enable_product_writes: bool = False
    export_max_bytes: int = Field(default=128 * 1024 * 1024, ge=1024)
    # Optional service-to-service access. Invalid or missing connection details
    # fail only this integration, not the existing product and RPA services.
    central_application_enabled: bool | None = False
    central_application_base_url: str | None = Field(default=None, repr=False)
    central_application_id: str = "product-library"
    central_application_token_file: Path | None = Field(default=None, repr=False)
    # Read-only category/schema lookup; disabled independently of product/RPA APIs.
    douyin_category_lookup_enabled: bool = False
    # Enable only after collector migration 0009 and the queue grants are installed.
    auto_precheck_enabled: bool = False
    # Enable only after a trusted listing client can supply shop SKU rules.
    sku_rule_precheck_enabled: bool = False
    # Category lookup and automatic prechecks use authorized Workers.
    worker_precheck_enabled: bool = False
    # Opt-in only after the direct execution clients and old queue are ready.
    direct_worker_precheck_enabled: bool = False
    # Stop new direct claims while allowing leased work to finish and report.
    direct_worker_precheck_drain: bool = False
    # Explicit per-device migration; an empty list keeps existing routing.
    # This is a comma-separated set of device UUIDs, not credentials.
    direct_workstation_precheck_devices: str = ""
    # These workstations accept only explicit device + shop requests, never the default queue.
    direct_workstation_precheck_targeted_devices: str = ""
    # Native RPA can run independently after the legacy executor is retired.
    native_workstation_precheck_enabled: bool = False
    # Set only after the former central precheck queue is confirmed drained.
    # Then workstation claims do not depend on the retired queue endpoint.
    direct_workstation_legacy_queue_drained: bool = False
    # Existing private persistent cache; direct prechecks temporarily retain
    # task metadata here. It never stores cookies or full Sessions.
    category_cache_file: Path | None = None

    @field_validator("central_application_enabled", mode="before")
    @classmethod
    def parse_optional_central_switch(cls, value):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes", "on"}:
                return True
            if normalized in {"false", "0", "no", "off", ""}:
                return False
        # Invalid optional integration config must not take existing APIs down.
        return None

    @field_validator("reporting_enabled", mode="before")
    @classmethod
    def parse_optional_reporting_switch(cls, value):
        # Bad optional reporting configuration must not prevent the product API
        # from starting.  The sender remains disabled until configuration is fixed.
        return cls.parse_optional_central_switch(value)

    @field_validator("reporting_group_snapshot_enabled", mode="before")
    @classmethod
    def parse_optional_snapshot_switch(cls, value):
        return cls.parse_optional_central_switch(value)

    @model_validator(mode="after")
    def check_postgres(self):
        if self.rpa_api_token and self.rpa_api_token_file:
            raise ValueError("RPA 访问凭据只能配置值或凭据文件其中一项")
        if self.database_url_file:
            if self.database_url:
                raise ValueError("数据库连接只能配置 URL 或凭据文件其中一项")
            self.database_url = self.database_url_file.read_text(encoding="utf-8").strip()
            if not self.database_url:
                raise ValueError("数据库连接凭据文件不能为空")
        if self.database_url and not self.database_url.startswith("postgresql+psycopg://"):
            raise ValueError("BACKEND_DATABASE_URL 必须使用 postgresql+psycopg")
        return self

    def configured_token(self) -> str:
        if self.api_token_file:
            return self.api_token_file.read_text(encoding="utf-8").strip()
        return self.api_token.get_secret_value() if self.api_token else ""

    def configured_rpa_token(self) -> str:
        if self.rpa_api_token_file:
            return self.rpa_api_token_file.read_text(encoding="utf-8").strip()
        return self.rpa_api_token.get_secret_value() if self.rpa_api_token else ""

    def configured_token_recovery_key(self) -> str:
        if self.token_recovery_key and self.token_recovery_key_file:
            return ""
        if self.token_recovery_key_file:
            try:
                return self.token_recovery_key_file.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                return ""
        return self.token_recovery_key.get_secret_value() if self.token_recovery_key else ""

    def configured_scoped_token_store(self) -> Path | None:
        if self.scoped_token_store_file:
            return self.scoped_token_store_file
        return self.category_cache_file.with_name("scoped-api-tokens.sqlite3") if self.category_cache_file else None

    def configured_precheck_group_rules(self) -> Path | None:
        if self.precheck_group_rules_file:
            return self.precheck_group_rules_file
        return self.category_cache_file.with_name("precheck-group-rules.sqlite3") if self.category_cache_file else None

    def configured_listing_readiness(self) -> Path | None:
        if self.listing_readiness_file:
            return self.listing_readiness_file
        return self.category_cache_file.with_name("listing-readiness.sqlite3") if self.category_cache_file else None

    def configured_listing_closure(self) -> Path | None:
        if self.listing_closure_file:
            return self.listing_closure_file
        return self.category_cache_file.with_name("listing-closure.sqlite3") if self.category_cache_file else None

    def configured_ai_workflow(self) -> Path | None:
        if self.ai_workflow_file:
            return self.ai_workflow_file
        return self.category_cache_file.with_name("ai-workflow.sqlite3") if self.category_cache_file else None


@lru_cache
def get_settings() -> Settings:
    return Settings()
