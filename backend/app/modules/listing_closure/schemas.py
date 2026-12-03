"""The listing relay contract and product-library batch input."""
from datetime import datetime
import hashlib
import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BatchProduct(StrictModel):
    productId: str = Field(min_length=8, max_length=128, pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    groupId: UUID
    productVersion: str = Field(pattern=r"^[a-f0-9]{64}$")
    shopIds: list[str] = Field(min_length=1, max_length=100)

    @field_validator("shopIds")
    @classmethod
    def unique_shops(cls, shops):
        if len(set(shops)) != len(shops) or any(not shop.isascii() or not shop.isdigit() or
                                                shop.startswith("0") or len(shop) > 32 for shop in shops):
            raise ValueError("店铺编号无效或重复")
        return shops


class Batch(StrictModel):
    batchId: UUID
    saleType: Literal[0, 1, 2]
    products: list[BatchProduct] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def unique_products(self):
        ids = [p.productId for p in self.products]
        if len(ids) != len(set(ids)) or sum(len(p.shopIds) for p in self.products) > 10000:
            raise ValueError("商品重复或店铺商品数量超限")
        return self


class Retry(StrictModel):
    batchId: UUID
    productId: str = Field(min_length=8, max_length=128, pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    shopId: str = Field(pattern=r"^[1-9][0-9]{0,31}$")
    previousAttemptId: UUID
    attemptId: UUID
    groupId: UUID
    productVersion: str = Field(pattern=r"^[a-f0-9]{64}$")


class MoveRetry(StrictModel):
    batchId: UUID
    productId: str = Field(min_length=8, max_length=128, pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    groupId: UUID
    productVersion: str = Field(pattern=r"^[a-f0-9]{64}$")


class Rules(StrictModel):
    version: int = Field(default=0, ge=0)
    enabled: bool = False
    publishedGroupId: UUID | None = None
    attributeFailedGroupId: UUID | None = None

    @model_validator(mode="after")
    def valid_groups(self):
        if self.enabled and (not self.publishedGroupId or not self.attributeFailedGroupId or
                             self.publishedGroupId == self.attributeFailedGroupId):
            raise ValueError("请分别选择已上架和待修正分组")
        return self


class Evidence(StrictModel):
    platformShopId: str = Field(pattern=r"^[1-9][0-9]{0,31}$")
    platformProductId: str = Field(pattern=r"^[1-9][0-9]{0,31}$")
    platformState: Literal["online", "draft", "offline"]
    confirmedAt: datetime
    evidenceRef: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")

    @field_validator("confirmedAt")
    @classmethod
    def aware(cls, value):
        if value.utcoffset() is None:
            raise ValueError("证据时间必须包含时区")
        return value


class Receipt(StrictModel):
    eventId: str = Field(pattern=r"^[a-f0-9]{64}$")
    cursor: str = Field(pattern=r"^[0-9]{1,18}$")
    schemaVersion: Literal[1]
    batchId: UUID
    taskId: str = Field(pattern=r"^[a-f0-9]{32}$")
    receiptId: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    attemptId: UUID
    attempt: int = Field(ge=1, le=100000)
    workerId: str = Field(pattern=r"^[a-f0-9]{32}$")
    libraryBase: str = Field(min_length=1, max_length=300)
    groupId: UUID
    productId: str = Field(min_length=8, max_length=128, pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    expectedProductVersion: str = Field(pattern=r"^[a-f0-9]{64}$")
    productVersion: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    jstShopId: str = Field(pattern=r"^[1-9][0-9]{0,31}$")
    saleType: Literal[0, 1, 2]
    outcome: Literal["published", "attribute_failed", "failed", "not_submitted", "pending", "draft_saved", "warehouse_saved"]
    submissionState: Literal["not_submitted", "unknown", "submitted"]
    revision: int = Field(ge=0, le=3)
    reasonCode: str | None = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    observedAt: datetime
    platform: Evidence | None

    @field_validator("observedAt")
    @classmethod
    def aware(cls, value):
        if value.utcoffset() is None:
            raise ValueError("回执时间必须包含时区")
        return value

    @model_validator(mode="after")
    def validate_outcome(self):
        identity = json.dumps([self.taskId, self.jstShopId, self.productId, self.revision],
                              ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if self.eventId != hashlib.sha256(identity.encode("utf-8")).hexdigest():
            raise ValueError("回执标识与任务不一致")
        if self.outcome == "published" and not (self.saleType == 0 and self.submissionState == "submitted" and
                self.productVersion == self.expectedProductVersion and self.revision == 3 and
                self.platform is not None and self.platform.platformState == "online"):
            raise ValueError("上架成功缺少独立在售证据")
        if self.outcome == "attribute_failed" and not (self.reasonCode in {"missing_attribute", "attribute_unmatched"}
                                                        and self.productVersion == self.expectedProductVersion):
            raise ValueError("属性失败无法关联商品版本")
        if self.outcome == "not_submitted" and self.submissionState != "not_submitted":
            raise ValueError("未提交状态与回执不一致")
        return self
