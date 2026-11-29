"""Store listing-specific feedback without changing product packages or prechecks."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator


class ListingIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["product", "shop", "compatibility", "platform"]
    code: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9_]+$")
    message: str = Field(min_length=1, max_length=500)
    tab: Literal["base", "images", "attributes", "sku"] | None = None
    fieldId: str | None = Field(default=None, max_length=100)

    @field_validator("message")
    @classmethod
    def remove_secrets(cls, value: str) -> str:
        value = re.sub(r"https?://\S+", "[链接已隐藏]", value, flags=re.I)
        value = re.sub(r"pdc_[A-Za-z0-9_-]+|Bearer\s+\S+", "[凭据已隐藏]", value, flags=re.I)
        return re.sub(r"\b(?:cookie|token|authorization)\s*[:=]\s*\S+", "[凭据已隐藏]", value, flags=re.I)


CacheText = Annotated[str, Field(min_length=1, max_length=200)]


def _cache_text(value: str) -> str:
    if re.search(r"https?://|pdc_[A-Za-z0-9_-]+|Bearer\s+|\b(?:cookie|token|authorization)\s*[:=]", value, re.I):
        raise ValueError("检查缓存不能包含链接或凭据")
    if any(ord(c) < 32 for c in value):
        raise ValueError("检查缓存包含无效字符")
    return value


class ListingCachedCategory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^\d{1,30}$")
    name: CacheText
    _safe_name = field_validator("name")(_cache_text)


class ListingCachedAttribute(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: CacheText
    name: CacheText
    values: list[CacheText] = Field(max_length=30)

    @field_validator("id", "name")
    @classmethod
    def safe_field(cls, value: str) -> str:
        return _cache_text(value)

    @field_validator("values")
    @classmethod
    def safe_values(cls, values: list[str]) -> list[str]:
        return [_cache_text(value) for value in values]


class ListingCachedSizeTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: CacheText
    name: str = Field(default="", max_length=200)
    _safe_fields = field_validator("id", "name")(_cache_text)


class ListingCheckCache(BaseModel):
    """Only the non-secret, versioned information required for conversion."""
    model_config = ConfigDict(extra="forbid")
    schemaVersion: Literal[1]
    adapterVersion: str = Field(min_length=1, max_length=40, pattern=r"^[a-zA-Z0-9.-]+$")
    accountKey: str = Field(pattern=r"^[a-f0-9]{64}$")
    title: str = Field(default="", max_length=200)
    category: list[ListingCachedCategory] = Field(default_factory=list, max_length=4)
    supplierAttributes: list[ListingCachedAttribute] = Field(default_factory=list, max_length=80)
    sizeTemplate: ListingCachedSizeTemplate | None = None
    warnings: list[CacheText] = Field(default_factory=list, max_length=20)

    _safe_title = field_validator("title")(_cache_text)

    @field_validator("warnings")
    @classmethod
    def safe_warnings(cls, values: list[str]) -> list[str]:
        return [_cache_text(value) for value in values]


class ListingSkuValue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: CacheText
    status: Literal["standard", "custom", "measure", "invalid", "unknown"]
    optionId: str | None = Field(default=None, pattern=r"^[1-9]\d{0,29}$")
    _safe_name = field_validator("name")(_cache_text)

    @model_validator(mode="after")
    def validate_option(self):
        if (self.status == "standard") != (self.optionId is not None):
            raise ValueError("标准规格值需要有效的平台选项 ID")
        return self


class ListingSkuDimension(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sourceName: CacheText
    platformName: CacheText | None = None
    platformId: str | None = Field(default=None, pattern=r"^[1-9]\d{0,29}$")
    required: StrictBool | None = None
    allowCustom: StrictBool | None = None
    values: list[ListingSkuValue] = Field(max_length=500)
    _safe_source = field_validator("sourceName")(_cache_text)

    @field_validator("platformName")
    @classmethod
    def safe_platform_name(cls, value: str | None) -> str | None:
        return _cache_text(value) if value is not None else None


class ListingSkuCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schemaVersion: Literal[1]
    categoryId: str = Field(pattern=r"^[1-9]\d{0,29}$")
    status: Literal["verified", "invalid", "unknown"]
    dimensions: list[ListingSkuDimension] = Field(max_length=3)

    @model_validator(mode="after")
    def validate_verified(self):
        if self.status == "verified":
            if not self.dimensions or any(not dimension.values for dimension in self.dimensions):
                raise ValueError("没有规格值时不能标记为已验证")
            if any(value.status in {"invalid", "unknown"} or
                   (value.status == "custom" and dimension.allowCustom is not True)
                   for dimension in self.dimensions for value in dimension.values):
                raise ValueError("未确认的规格值不能标记为已验证")
        return self


class ListingReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    productId: str = Field(min_length=8, max_length=128, pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    groupId: str = Field(pattern=r"^[a-f0-9-]{36}$")
    shopId: str = Field(pattern=r"^\d{1,30}$")
    shopName: str = Field(min_length=1, max_length=100)
    stage: Literal["check", "publish"]
    status: Literal["ready", "blocked", "success", "failed", "unknown"]
    observedAt: datetime
    clockAdjusted: bool = False
    issues: list[ListingIssue] = Field(default_factory=list, max_length=100)
    checkCache: ListingCheckCache | None = None
    skuCheck: ListingSkuCheck | None = None

    @field_validator("observedAt")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("检查时间缺少时区")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def validate_status(self):
        if self.stage == "check" and self.status not in {"ready", "blocked", "unknown"}:
            raise ValueError("检查状态无效")
        if self.stage == "publish" and self.status not in {"success", "failed", "unknown"}:
            raise ValueError("上架状态无效")
        if self.status in {"ready", "success"} and self.issues:
            raise ValueError("通过结果不能包含问题")
        if self.status in {"blocked", "failed"} and not self.issues:
            raise ValueError("未通过时需要说明原因")
        if self.checkCache is not None and self.stage != "check":
            raise ValueError("只有检查结果可以包含缓存")
        if self.checkCache is not None and self.status == "ready" and not self.checkCache.category:
            raise ValueError("通过的检查缓存必须包含类目")
        if self.skuCheck is not None:
            if self.stage != "check":
                raise ValueError("只有检查结果可以包含规格规则")
            if self.status == "ready" and self.skuCheck.status != "verified":
                raise ValueError("SKU 规则未确认或不符合时不能标记为通过")
            if self.skuCheck.status == "invalid" and (self.status != "blocked" or
                    not any(issue.code == "sku_platform_rule" for issue in self.issues)):
                raise ValueError("规格不符合时需要相应的问题记录")
            if self.skuCheck.status == "unknown" and not any(issue.code == "sku_rule_unknown" for issue in self.issues):
                raise ValueError("规格未确认时需要相应的问题记录")
            if self.checkCache is not None and self.checkCache.category and self.checkCache.category[-1].id != self.skuCheck.categoryId:
                raise ValueError("SKU 规则类目与检查类目不一致")
        return self


class ListingReports(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reports: list[ListingReport] = Field(min_length=1, max_length=100)


class ListingStoreUnavailable(Exception):
    pass


class ListingReadinessStore:
    def __init__(self, path: Path | None):
        self.path = path

    def _open(self, create: bool):
        if self.path is None or self.path.is_symlink():
            raise ListingStoreUnavailable()
        try:
            if not create and not self.path.exists():
                return None
            if create:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_mode & 0o077):
                raise ListingStoreUnavailable()
            db = sqlite3.connect(str(self.path), timeout=10)
            if create:
                db.execute("CREATE TABLE IF NOT EXISTS listing_reports (product_id TEXT NOT NULL, shop_id TEXT NOT NULL, "
                           "stage TEXT NOT NULL, observed_at TEXT NOT NULL, payload TEXT NOT NULL, "
                           "PRIMARY KEY(product_id,shop_id,stage))")
            return db
        except (OSError, sqlite3.Error):
            raise ListingStoreUnavailable() from None

    def save(self, reports: list[ListingReport]) -> int:
        db = self._open(True)
        try:
            changed = 0
            with db:
                for report in reports:
                    payload = report.model_dump(mode="json")
                    # ISO UTC sorts chronologically and keeps older offline deliveries
                    # from replacing newer reports for the same product and shop.
                    timestamp = report.observedAt.isoformat(timespec="microseconds")
                    changed += db.execute("INSERT INTO listing_reports VALUES(?,?,?,?,?) "
                        "ON CONFLICT(product_id,shop_id,stage) DO UPDATE SET "
                        "observed_at=excluded.observed_at,payload=excluded.payload "
                        "WHERE excluded.observed_at >= listing_reports.observed_at",
                        (report.productId, report.shopId, report.stage, timestamp,
                         json.dumps(payload, ensure_ascii=False, separators=(",", ":")))).rowcount
            return changed
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise ListingStoreUnavailable() from None
        finally:
            db.close()

    def read(self, product_ids: list[str]) -> list[dict]:
        if not product_ids:
            return []
        db = self._open(False)
        if db is None:
            return []
        try:
            placeholders = ",".join("?" for _ in product_ids)
            rows = db.execute(f"SELECT payload FROM listing_reports WHERE product_id IN ({placeholders}) "
                              "ORDER BY observed_at DESC", product_ids).fetchall()
            return [json.loads(row[0]) for row in rows]
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise ListingStoreUnavailable() from None
        finally:
            db.close()
