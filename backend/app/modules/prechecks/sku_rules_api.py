"""Shop-scoped SKU rule cache and read-only product conversion plans."""
from __future__ import annotations

import re
import json
import time
from threading import Lock
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.config import get_settings
from app.core.security.access import require_api_access, require_permission
from app.core.security.scoped_tokens import Principal
from app.modules.category_lookup.cache import CacheUnavailable, CategoryCache, DOUYIN_SKU_CACHE_KIND, SKU_RULE_CACHE_KIND
from app.modules.category_lookup.api import AutoSchemaBody, SchemaBody, _shops, get_central, get_lookup, schema, schema_auto
from app.modules.category_lookup.client import DouyinCategoryClient
from app.modules.central.client import CentralApplicationClient
from app.modules.products.api import get_service
from app.modules.products.service import ProductService
from .douyin_sku_rules import describe_douyin_sku_rules
from .sku_rules import plan_sku_rules, sanitize_product_rule, sku_check_result
from .sku_rules_cache import MAX_AGE_SECONDS, choose_cached_rule, fresh_rule


router = APIRouter(prefix="/api/v1/sku-rules", tags=["sku-rules"], dependencies=[Depends(require_api_access)])
Actor = Annotated[Principal, Depends(require_api_access)]
Service = Annotated[ProductService, Depends(get_service)]
_douyin_locks = [Lock() for _ in range(64)]


class RuleScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accountKey: str = Field(pattern=r"^[a-f0-9]{64}$")
    shopId: str = Field(pattern=r"^[1-9]\d{0,29}$")
    categoryId: str = Field(pattern=r"^[1-9]\d{0,29}$")


class CategoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    categoryId: str = Field(pattern=r"^[1-9]\d{0,29}$")


class DouyinCategoryRequest(CategoryRequest):
    categoryId: str = Field(pattern=r"^[1-9]\d{0,19}$")
    title: str = Field(default="商品", max_length=10000)
    refresh: bool = False
    shopId: UUID | None = None


class PlanRequest(RuleScope):
    productId: str = Field(min_length=8, max_length=128,
                           pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    expectedVersion: str = Field(pattern=r"^[a-f0-9]{64}$")
    shopName: str = Field(min_length=1, max_length=100)
    refresh: bool = False
    generation: int | None = Field(default=None, ge=0)
    rule: dict[str, Any] | None = None

    @field_validator("shopName")
    @classmethod
    def safe_shop_name(cls, value):
        value = value.strip()
        if (not value or re.search(r"https?://|pdc_[A-Za-z0-9_-]+|Bearer\s+|\b(?:cookie|token|authorization)\s*[:=]", value, re.I)
                or any(ord(char) < 32 for char in value)):
            raise ValueError("店铺名称无效")
        return value


def _cache() -> CategoryCache:
    return CategoryCache(get_settings().category_cache_file)


def _scope(body: RuleScope) -> str:
    return body.accountKey + ":" + body.shopId


@router.post("/douyin/category", dependencies=[Depends(require_permission("category.read"))])
def douyin_category_rules(body: DouyinCategoryRequest, response: Response, principal: Actor,
                          central: Annotated[CentralApplicationClient, Depends(get_central)],
                          lookup: Annotated[DouyinCategoryClient, Depends(get_lookup)]):
    """Read the existing Douyin precheck cache, fetching the schema on a miss."""
    response.headers["Cache-Control"] = "no-store"
    if not getattr(lookup.settings, "sku_rule_precheck_enabled", False):
        return {"status": "disabled", "categoryId": body.categoryId}
    authorized_shops = sorted(str(shop.shop_id) for shop in _shops(central))
    if body.shopId and str(body.shopId) not in authorized_shops:
        raise HTTPException(403, "店铺未授权或登录状态不可用")
    if not authorized_shops:
        raise HTTPException(503, "没有可用的抖店登录状态")
    try:
        cache = CategoryCache(lookup.settings.category_cache_file)
        with _douyin_locks[hash(body.categoryId) % len(_douyin_locks)]:
            def rules():
                if body.shopId:
                    value = cache.fresh_douyin_sku_rule(str(body.shopId), body.categoryId)
                    return [value] if value else []
                return cache.fresh_douyin_sku_rules(body.categoryId, authorized_shops)
            rows = rules()
            fetched = body.refresh or not rows
            if fetched:
                # Reuse the same authorized shop and platform request as the
                # attributes form; its delivery writes the SKU definitions. An
                # attribute response can succeed without SKU rules, so only
                # call this a refresh if the selected shop's SKU generation
                # actually advanced. Keep an older cache entry for normal reads.
                before = {shop: cache.get(DOUYIN_SKU_CACHE_KIND, shop, body.categoryId)
                          for shop in authorized_shops}
                if body.shopId:
                    schema(SchemaBody(shopId=body.shopId, categoryId=body.categoryId, title=body.title, refresh=True),
                           response, central, lookup)
                    fetched_shop = str(body.shopId)
                else:
                    result = schema_auto(AutoSchemaBody(categoryId=body.categoryId, title=body.title, refresh=True),
                                         response, central, lookup)
                    fetched_shop = str(result.shopId)
                old = before.get(fetched_shop)
                new = cache.get(DOUYIN_SKU_CACHE_KIND, fetched_shop, body.categoryId)
                old_generation = old.get("generation", 0) if isinstance(old, dict) else 0
                new_generation = new.get("generation", 0) if isinstance(new, dict) else 0
                if (fetched_shop not in before or type(old_generation) is not int
                        or type(new_generation) is not int or new_generation <= old_generation):
                    return {"status": "rule_missing", "categoryId": body.categoryId}
                rows = rules()
            if not rows:
                return {"status": "rule_missing", "categoryId": body.categoryId}
            signatures = {json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) for row in rows}
            if len(signatures) != 1:
                return {"status": "inconsistent", "categoryId": body.categoryId}
            guidance = describe_douyin_sku_rules(rows[0])
            if guidance is None:
                return {"status": "rule_missing", "categoryId": body.categoryId}
            return {"status": "available", "categoryId": body.categoryId, "source": "douyin",
                    "fromCache": not fetched, "scope": "shop" if body.shopId else "cached_consensus",
                    "shopId": str(body.shopId) if body.shopId else None, "rule": rows[0], "guidance": guidance}
    except CacheUnavailable:
        raise HTTPException(503, "规格规则缓存暂不可用") from None


@router.post("/category", dependencies=[Depends(require_permission("category.read"))])
def category_rules(body: CategoryRequest, response: Response, principal: Actor):
    """Expose the shared form only when cached shop definitions agree."""
    response.headers["Cache-Control"] = "no-store"
    try:
        cache = _cache()
        fresh = [row for row in cache.sku_rules(body.categoryId) if fresh_rule(row)]
        agreed = choose_cached_rule(fresh)
    except CacheUnavailable:
        raise HTTPException(503, "规格规则缓存暂不可用") from None
    if not fresh:
        return {"status": "rule_missing", "categoryId": body.categoryId, "shops": []}
    shops = list({(row.get("shopId"), row["shopName"]) for row in fresh if isinstance(row.get("shopId"), str)})
    names = [{"id": shop_id, "name": name} for shop_id, name in sorted(shops)]
    if agreed is None:
        return {"status": "inconsistent", "categoryId": body.categoryId, "shops": names}
    return {"status": "available", "categoryId": body.categoryId, "shops": names,
            "expiresAt": min(row["fetchedAt"] for row in fresh) + MAX_AGE_SECONDS, "rule": agreed["rule"]}


@router.post("/read", dependencies=[Depends(require_permission("category.read"))])
def read_rule(body: RuleScope, response: Response, principal: Actor):
    response.headers["Cache-Control"] = "no-store"
    try:
        cache = _cache()
        value = cache.get(SKU_RULE_CACHE_KIND, _scope(body), body.categoryId)
        generation = cache.sku_rule_generation(_scope(body), body.categoryId)
    except CacheUnavailable:
        raise HTTPException(503, "规格规则缓存暂不可用") from None
    if not fresh_rule(value):
        return {"status": "rule_missing", "generation": generation}
    return {"status": "available", "generation": generation, "shopId": body.shopId,
            "shopName": value["shopName"], "categoryId": body.categoryId,
            "fetchedAt": value["fetchedAt"], "expiresAt": value["fetchedAt"] + MAX_AGE_SECONDS,
            "rule": value["rule"]}


@router.post("/plan", dependencies=[Depends(require_permission("product.update"))])
def plan(body: PlanRequest, response: Response, principal: Actor, service: Service):
    response.headers["Cache-Control"] = "no-store"
    details = service.detail(body.productId, allowed_groups=principal.groups)
    snapshot = service.edit_snapshot(body.productId, allowed_groups=principal.groups)
    if snapshot.get("version") != body.expectedVersion:
        raise HTTPException(409, "商品已变化，请重新读取后检查")
    category = snapshot.get("category") or []
    category_id = str(category[-1].get("id") or "") if category and isinstance(category[-1], dict) else ""
    if not category_id and details["product"].get("source_platform") == "douyin":
        category_id = str(snapshot.get("sourceCategoryId") or "")
    if category_id != body.categoryId:
        raise HTTPException(409, "当前商品类目与所查规则不一致")
    try:
        cache = _cache()
        scope = _scope(body)
        generation = cache.sku_rule_generation(scope, body.categoryId)
        value = cache.get(SKU_RULE_CACHE_KIND, scope, body.categoryId)
        if body.rule is None and (body.refresh or not fresh_rule(value)):
            return {"status": "rule_missing", "generation": generation}
        cached = fresh_rule(value)
        if body.rule is not None:
            try:
                rule = sanitize_product_rule(body.rule)
            except ValueError as error:
                raise HTTPException(422, str(error)) from None
            # The explicit permission authorizes shared rule metadata; product
            # access itself remains restricted to the Token's allowed groups.
            can_write = principal.has("category.rules_write")
            if can_write:
                if body.generation is None:
                    raise HTTPException(409, "规则版本缺失，请重新读取")
                candidate = {"formatVersion": 1, "source": "jushuitan-douyin", "shopId": body.shopId,
                             "shopName": body.shopName, "fetchedAt": int(time.time()), "rule": rule}
                if cache.put_sku_rule(scope, body.categoryId, candidate, body.generation):
                    value, cached, generation = candidate, True, body.generation + 1
                else:
                    value = cache.get(SKU_RULE_CACHE_KIND, scope, body.categoryId)
                    generation = cache.sku_rule_generation(scope, body.categoryId)
                    if not fresh_rule(value):
                        raise HTTPException(409, "规格规则已变化，请重新读取")
                    rule, cached = value["rule"], True
            else:
                cached = False
        else:
            rule = value["rule"]
    except CacheUnavailable:
        raise HTTPException(503, "规格规则缓存暂不可用") from None
    calculated = plan_sku_rules(snapshot, rule)
    result = sku_check_result(calculated, body.categoryId)
    return {"status": "checked", "shopId": body.shopId, "categoryId": body.categoryId,
            "productId": body.productId, "version": snapshot["version"], "cached": cached,
            "generation": generation, "skuCheck": result, "plan": calculated}
