"""Durable, read-only checks for newly saved product packages."""
from collections import Counter
from decimal import Decimal, InvalidOperation
from threading import Lock

from fastapi import Response

from app.modules.category_lookup.api import (
    AutoSchemaBody, PredictBody, PredictManualBody, PredictResponse, SchemaResponse, predict, predict_manual, schema_auto,
)
from app.modules.category_lookup.client import DouyinCategoryClient
from app.modules.category_lookup.attribute_values import UNVERIFIED, measure_valid, multi_measure_parts, multi_measure_valid, normalize_multi_values
from app.modules.central.client import CentralApplicationClient
from app.modules.products.service import ProductService
from app.modules.products.title import title_units
from app.modules.category_lookup.cache import CacheUnavailable, CategoryCache
from .douyin_sku_rules import check_douyin_sku

_schema_locks = [Lock() for _ in range(64)]
_SKU_RULE_NOT_RETURNED = object()


def _field_values(field, fields: list, source: list, target: list, platform: str):
    names = Counter(str(field.label).strip() for field in fields)
    value = None
    if platform in {"pinduoduo", "jushuitan"}:
        saved = [item for item in target if item["id"] == field.id]
        if saved:
            value = saved[0].get("valueItems") or saved[0]["values"]
    elif platform == "douyin":
        exact = [item for item in source if item["id"] and item["id"] == field.id]
        if len(exact) == 1:
            value = exact[0].get("valueItems") or exact[0]["values"]
        elif len(exact) > 1:
            value = []
    if value is None and platform != "jushuitan":
        same_name = [item for item in source if item["name"].strip() == field.label.strip()]
        if names[field.label.strip()] == 1 and len(same_name) == 1:
            value = same_name[0].get("valueItems") or same_name[0]["values"]
    normalized = []
    for item in value or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            value_id = str(item.get("valueId") or "0").strip()
        else:
            name, value_id = str(item).strip(), "0"
        if name:
            normalized.append({"valueId": value_id, "name": name})
    return normalize_multi_values(field, normalized)


def _attribute_problem(field, values: list[dict]) -> str | None:
    if not values:
        return "未填写" if field.required else None
    control = getattr(field, "control", "text")
    if getattr(field, "ruleStatus", "unknown") != "confirmed" or control == "unknown":
        return UNVERIFIED
    if control == "single" and len(values) != 1:
        return "只能选择一项"
    maximum = getattr(field, "maxValues", None)
    if control in ("multi", "multi_measure") and maximum is not None and len(values) > maximum:
        return f"最多选{maximum}项"
    if control == "multi_measure":
        checks = [multi_measure_valid(value["name"], getattr(field, "multiMeasureRule", None), field.options)
                  for value in values]
        if any(check is None for check in checks):
            return UNVERIFIED
        if not all(checks):
            return "格式无效"
        # The platform's fabric composition property explicitly requires the
        # percentages to total 100%. Do not apply this to other measure fields.
        rule = getattr(field, "multiMeasureRule", None)
        if field.id == "785" and rule and len(rule.units) == 1 and rule.units[0].label == "%":
            parts = [multi_measure_parts(value["name"], rule, field.options) for value in values]
            if any(part is None for part in parts):
                return UNVERIFIED
            if len({part[0] for part in parts}) != len(parts):
                return "不可重复"
            if sum(part[1] for part in parts) != Decimal("100"):
                return "含量总和需为100%"
    if control == "measure":
        if len(values) != 1:
            return "格式无效"
        valid = measure_valid(values[0]["name"], getattr(field, "measureTemplates", []))
        if valid is None:
            return UNVERIFIED
        if not valid:
            return "格式无效"
    if control == "number":
        try:
            if any(not Decimal(value["name"]).is_finite() for value in values):
                return "数字无效"
        except (InvalidOperation, ValueError):
            return "数字无效"
    if control in ("single", "multi") and not field.options and getattr(field, "allowCustom", None) is False:
        return UNVERIFIED
    if field.options and getattr(field, "allowCustom", None) is False:
        option_ids = Counter(option.value.strip() for option in field.options)
        labels = Counter(option.label.strip() for option in field.options)
        if any((option_ids[value["valueId"]] != 1 if value["valueId"] not in {"", "0"}
                else labels[value["name"]] != 1) for value in values):
            return "包含无效选项"
    return None


def _attribute_problems(fields: list, source: list, target: list, platform: str) -> list[tuple[object, str]]:
    return [(field, problem) for field in fields
            if (problem := _attribute_problem(field, _field_values(field, fields, source, target, platform)))]


def _missing_required(fields: list, source: list, target: list, platform: str) -> list[str]:
    """Compatibility helper used by focused tests and older callers."""
    return [field.label for field, problem in _attribute_problems(fields, source, target, platform)
            if problem == "未填写"]


def _add_issue(result: dict, code: str, message: str, tab: str, **location) -> None:
    result["issues"].append(message)
    result["issueDetails"].append({"code": code, "message": message, "tab": tab, **location})


def _main_image(detail: dict) -> str:
    value = detail["product"].get("main_image_url")
    if value:
        return str(value)
    return next((str(item.get("source_url") or "") for item in detail["images"]
                 if item.get("image_type") == "main" and item.get("source_url")), "")


def _check_direct_sku(result: dict, product_id: str, category_id: str, service: ProductService,
                      rule=_SKU_RULE_NOT_RETURNED, *, shop_id: str | None = None) -> bool:
    """Add SKU issues without editing the saved category, product, or groups.

    A missing, expired, inconsistent, or unavailable rule is indeterminate:
    it must not cause a passing result or automatic routing to another group.
    """
    if rule is _SKU_RULE_NOT_RETURNED:
        try:
            rule = (CategoryCache(service.settings.category_cache_file).fresh_douyin_sku_rule(shop_id, category_id)
                    if shop_id else None)
        except CacheUnavailable:
            rule = None
    snapshot = service.repository.edit_snapshot(product_id)
    selected = snapshot.get("category") or []
    snapshot_category = (str(selected[-1].get("id") or "") if selected and isinstance(selected[-1], dict)
                         else str(snapshot.get("sourceCategoryId") or ""))
    if snapshot_category != category_id:
        _add_issue(result, "sku_rule_unknown", "商品类目已变化，请重新预检", "sku", fieldId="specGroups")
        return True
    evidence, problems, unverified = check_douyin_sku(snapshot, category_id, rule)
    result["skuCheck"] = evidence
    for message in problems:
        _add_issue(result, "sku_platform_rule", message, "sku", fieldId="specGroups")
    if unverified:
        _add_issue(result, "sku_rule_unknown", "SKU 规格规则未确认：" + "；".join(unverified),
                   "sku", fieldId="specGroups")
    return bool(unverified)


def check_product(product_id: str, service: ProductService, central: CentralApplicationClient,
                  lookup: DouyinCategoryClient, *, schema_override: SchemaResponse | None = None,
                  prediction_override: PredictResponse | None = None, sku_rule_override=_SKU_RULE_NOT_RETURNED) -> dict:
    detail = service.repository.detail(product_id)
    if not detail:
        raise ValueError("商品不存在")
    row = detail["product"]
    platform, title = row["source_platform"], row["title"] or ""
    result = {"productId": product_id, "title": title, "status": "ready",
              "issues": [], "issueDetails": []}
    if not title.strip():
        _add_issue(result, "title_missing", "商品标题未填写", "base", fieldId="title")
    elif title_units(title.strip()) > 60:
        _add_issue(result, "title_too_long", "商品标题长度超过 60", "base", fieldId="title")
    image_url = _main_image(detail)
    if not image_url and not any(item.get("image_type") == "main" and item.get("rel_path")
                                 for item in detail["images"]):
        _add_issue(result, "main_image_missing", "商品主图未填写", "images", fieldId="mainImages")
    skus = detail["skus"]
    if not skus:
        _add_issue(result, "sku_missing", "SKU 规格未填写", "sku", fieldId="skus")
    elif (detail.get("transferRef") or {}).get("costVersion") != 1:
        for index, sku in enumerate(skus):
            try:
                price = Decimal(str(sku["current_price"]))
                invalid = not price.is_finite() or price <= 0
            except (InvalidOperation, TypeError, ValueError):
                invalid = True
            if invalid:
                _add_issue(result, "sku_price_invalid", f"第 {index + 1} 个 SKU 价格无效", "sku",
                           fieldId="price", skuIndex=index, skuId=str(sku.get("sku_id") or ""))
    needs_prediction = not detail["targetCategory"] and (
        platform in {"pinduoduo", "jushuitan"} or (platform == "douyin" and product_id.startswith("manual:"))
    )
    if needs_prediction and (platform in {"pinduoduo", "jushuitan"} or not detail["sourceCategoryId"]):
        prediction = prediction_override or (
            predict(PredictBody(productId=product_id), Response(), central, lookup, service)
            if platform == "pinduoduo" else
            predict_manual(PredictManualBody(title=title, imageUrl=image_url), Response(), central, lookup))
        result["prediction"] = prediction.model_dump(mode="json")
        if not prediction.missing:
            message = "待选择类目" if prediction.candidates else "未找到推荐类目，请手动选择"
            _add_issue(result, "category_confirmation_required", message, "base", fieldId="category")
        non_category = [item for item in result["issueDetails"]
                        if item["code"] != "category_confirmation_required"]
        result["status"] = "needs_completion" if prediction.missing or non_category else "needs_category"
        return result
    category_id = (detail["sourceCategoryId"] if platform == "douyin" else
                   detail["targetCategory"][-1]["id"] if platform in {"pinduoduo", "jushuitan"} and detail["targetCategory"] else None)
    if not category_id:
        _add_issue(result, "category_missing", "类目未选择", "base", fieldId="category")
        result["status"] = "needs_category"
        return result
    # Coalesce simultaneous first requests for the same category; subsequent
    # checks use the existing category cache until the user refreshes it.
    with _schema_locks[hash(category_id) % len(_schema_locks)]:
        if schema_override is not None:
            if schema_override.categoryId != category_id:
                raise ValueError("预检类目已变化")
            schema = schema_override
        else:
            schema = schema_auto(AutoSchemaBody(categoryId=category_id, title=title), Response(), central, lookup)
    problems = _attribute_problems(schema.attributes, detail["sourceAttributes"],
                                   detail["targetAttributes"], platform)
    unverified = any(problem == UNVERIFIED for _, problem in problems)
    for field, problem in problems:
        if problem == UNVERIFIED:
            continue
        _add_issue(result, "attribute_invalid" if problem != "未填写" else "attribute_missing",
                   f"{field.label}{problem}", "attributes", fieldId=field.id)
    pictures = {item.get("id") for item in detail.get("attributePictures", []) if item.get("url")}
    for field in schema.attributes:
        picture = getattr(field, "pictureRule", None)
        if picture is not None and picture.required and picture.id not in pictures:
            _add_issue(result, "attribute_picture_missing", f"{picture.label}未填写", "attributes",
                       fieldId=f"picture-{field.id}")
    sku_unverified = False
    if getattr(getattr(service, "settings", None), "sku_rule_precheck_enabled", False):
        shop_id = getattr(schema, "shopId", None)
        sku_unverified = _check_direct_sku(result, product_id, str(category_id), service, sku_rule_override,
                                           shop_id=str(shop_id) if shop_id else None)
    if unverified:
        # This is our incomplete check, not a rejection reported by the platform.
        # Keep the saved values untouched and do not claim a successful check.
        result["issues"].append("属性预检未完成")
    result["status"] = "failed" if (unverified or sku_unverified) else "needs_completion" if result["issues"] else "ready"
    return result
