"""Read and check category SKU rules from the existing Douyin schema request.

The projection deliberately contains category definitions only. It never
contains, or writes, product SKU values, image URLs or shop credentials.
"""
from __future__ import annotations

import json
import re
from typing import Any

_ALIASES = {"颜色": "颜色分类", "尺码": "尺码大小"}
_UNSAFE = re.compile(r"https?://|pdc_[A-Za-z0-9_-]+|Bearer\s+|\b(?:cookie|token|authorization|password)\s*[:=]", re.I)
_MAX_BYTES = 4 * 1024 * 1024


def _scalar(value: Any) -> bool:
    return (value is None or type(value) is bool or
            (type(value) is int and abs(value) <= 9007199254740991) or
            (isinstance(value, str) and len(value) <= 300 and not _UNSAFE.search(value)
             and not any(ord(char) < 32 for char in value)))


def read_douyin_sku_rules(value: Any) -> dict | None:
    """Reject unknown structures instead of accidentally caching product data."""
    if not isinstance(value, dict):
        return None
    try:
        if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")) > _MAX_BYTES:
            return None
        count = [0]

        def fields(obj, allowed):
            if not isinstance(obj, dict) or set(obj) - allowed or any(not _scalar(v) for v in obj.values()):
                raise ValueError()
            return dict(obj)

        def options(rows, depth=0):
            if not isinstance(rows, list) or depth > 8:
                raise ValueError()
            result = []
            for row in rows:
                count[0] += 1
                if count[0] > 20000 or not isinstance(row, dict):
                    raise ValueError()
                item = fields({k: v for k, v in row.items() if k != "children"},
                              {"cp_id", "cpv_id", "is_leaf", "value", "disabled", "available", "hidden"})
                if "children" in row:
                    item["children"] = options(row["children"], depth + 1)
                result.append(item)
            return result

        def item(row, candidate=False):
            if not isinstance(row, dict):
                raise ValueError()
            result = fields({k: v for k, v in row.items() if k != "additions"},
                            {"required", "available", "hidden", "disabled"} | ({"id"} if candidate else set()))
            addition = row.get("additions")
            if not isinstance(addition, dict):
                raise ValueError()
            result["additions"] = fields({k: v for k, v in addition.items() if k != "property_values"},
                {"cp_id", "name", "support_diy", "support_remark", "ui_type", "is_default", "has_measure_templates"})
            if "property_values" in addition:
                result["additions"]["property_values"] = options(addition["property_values"])
            return result

        result = fields({k: v for k, v in value.items() if k not in {"items", "additions"}},
                        {"required", "available", "hidden", "disabled"})
        raw_items, additions = value.get("items"), value.get("additions")
        if not isinstance(raw_items, list) or len(raw_items) > 100 or not isinstance(additions, dict):
            raise ValueError()
        result["items"] = [item(row) for row in raw_items]
        result["additions"] = fields({k: v for k, v in additions.items() if k != "spec_candidate_rules"},
            {"support_diy", "disable_add", "spec_limit", "spec_single_limit", "spec_value_limit",
             "spec_item_len_limit", "spec_value_len_limit"})
        if "spec_candidate_rules" in additions:
            candidates = additions["spec_candidate_rules"]
            if not isinstance(candidates, list) or len(candidates) > 100:
                raise ValueError()
            result["additions"]["spec_candidate_rules"] = [item(row, True) for row in candidates]
        return result
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError):
        return None


def _id(value: Any) -> str | None:
    if type(value) not in (int, str):
        return None
    text = str(value)
    return text if re.fullmatch(r"[1-9]\d{0,29}", text) else None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _spec_name(value: Any, *, strip_count: bool = False) -> str:
    name = _text(value)
    if strip_count:
        # The existing product editor treats a trailing numeric parenthesis as
        # a collector's displayed value count, not part of the dimension name.
        name = re.sub(r"\s*[（(]\d+[）)]\s*$", "", name).strip()
    return _ALIASES.get(name, name)


def _options(values: Any, expected_id: str | None) -> tuple[dict[str, set[str]], bool, set[str]]:
    result: dict[str, set[str]] = {}
    unavailable: set[str] = set()
    complete = isinstance(values, list)

    def visit(rows, inherited_unavailable=False):
        nonlocal complete
        for row in rows:
            flagged = (inherited_unavailable or row.get("disabled") is True or row.get("available") is False
                       or row.get("hidden") is True or any(row.get(key) is not None and type(row[key]) is not bool
                                                         for key in ("disabled", "available", "hidden")))
            children = row.get("children")
            if children:
                visit(children, flagged)
            if row.get("is_leaf") is True:
                name, option_id = _text(row.get("value")), _id(row.get("cpv_id"))
                if flagged:
                    complete = False
                    if name:
                        unavailable.add(name)
                elif not name or not option_id or not expected_id or _id(row.get("cp_id")) != expected_id:
                    complete = False
                else:
                    result.setdefault(name, set()).add(option_id)
            elif not children:
                # A missing branch or an unknown leaf marker is not a complete tree.
                complete = False
    if complete:
        visit(values)
    return result, complete, unavailable


def check_douyin_sku(snapshot: dict, category_id: str, rules: Any) -> tuple[dict, list[str], list[str]]:
    """Return evidence and problems without changing the source product."""
    empty = {"schemaVersion": 1, "categoryId": category_id, "status": "unknown", "dimensions": []}
    rule = read_douyin_sku_rules(rules)
    if (rule is None or rule.get("disabled") is True or rule.get("available") is False or rule.get("hidden") is True
            or any(rule.get(key) is not None and type(rule[key]) is not bool for key in ("disabled", "available", "hidden"))
            or not isinstance(snapshot, dict)
            or not isinstance(snapshot.get("specGroups"), list)):
        return empty, [], ["抖店未返回可识别的 SKU 规则"]
    fields = [row for row in rule["items"] if row.get("hidden") is not True and row.get("available") is not False]
    fields += [row for row in rule["additions"].get("spec_candidate_rules", [])
               if row.get("hidden") is not True and row.get("available") is not False]
    groups = snapshot["specGroups"]
    dimensions, invalid, unknown, matched = [], [], [], set()
    unmatched_group = False
    if not groups:
        return empty, [], ["商品没有可核对的规格"]
    for group in groups:
        name = _text(group.get("name")) if isinstance(group, dict) else ""
        values = group.get("values") if isinstance(group, dict) else None
        if not name or not _scalar(name) or not isinstance(values, list) or len(values) > 500:
            unknown.append("商品规格结构无法识别")
            unmatched_group = True
            continue
        canonical = _spec_name(name)
        candidates = [field for field in fields if _spec_name(field["additions"].get("name")) == canonical]
        # Preserve exact matches when a platform really uses the suffix; only
        # try the established collector count format if no exact field exists.
        if not candidates and (without_count := _spec_name(name, strip_count=True)) != canonical:
            candidates = [field for field in fields if _spec_name(field["additions"].get("name")) == without_count]
        field = candidates[0] if len(candidates) == 1 else None
        if field is not None and id(field) in matched:
            field = None
        if field is None:
            unmatched_group = True
        addition = field["additions"] if field else {}
        platform_name = _text(addition.get("name")) or None
        platform_id = _id(addition.get("cp_id"))
        required = field.get("required") if field and type(field.get("required")) is bool else None
        support = addition.get("support_diy")
        allow = support if type(support) is bool else None
        # The actual cascader component reads an absent support_diy as false;
        # no such inference is made for other control types.
        if allow is None and addition.get("ui_type") == "cascader_multi_select":
            allow = False
        if field:
            matched.add(id(field))
        options, complete, unavailable = _options(addition.get("property_values"), platform_id)
        known_ui = (field is not None and field.get("disabled") is not True
                    and all(field.get(key) is None or type(field[key]) is bool for key in ("disabled", "available", "hidden"))
                    and addition.get("ui_type") in {"cascader_multi_select", "text"})
        if addition.get("has_measure_templates"):
            complete, allow = False, None
        item = {"sourceName": name, "platformName": platform_name, "platformId": platform_id,
                "required": required, "allowCustom": allow, "values": []}
        if not values:
            unknown.append(f"{name}没有规格值")
        for entry in values:
            value = _text(entry.get("name")) if isinstance(entry, dict) else ""
            if not value or not _scalar(value):
                unknown.append(f"{name}包含无法识别的规格值")
                continue
            matches = options.get(value, set())
            option_id = next(iter(matches)) if len(matches) == 1 else None
            if not known_ui or value in unavailable or addition.get("has_measure_templates"):
                status, option_id = "unknown", None
            elif option_id:
                status = "standard"
            elif len(matches) > 1:
                status = "unknown"
            elif allow is True:
                status = "custom"
            elif allow is False and complete and options:
                status = "invalid"
            else:
                status = "unknown"
            item["values"].append({"name": value, "status": status, "optionId": option_id})
            if status == "invalid":
                invalid.append(f"{name}“{value}”不在抖店允许的规格选项中")
            elif status == "unknown":
                unknown.append(f"{name}“{value}”的抖店规则未确认")
        dimensions.append(item)
    for field in rule["items"]:
        if field.get("required") is True and field.get("hidden") is not True and field.get("available") is not False and id(field) not in matched:
            name = _text(field["additions"].get("name"))
            if field.get("disabled") is True:
                unknown.append(f"抖店规格“{name or '未知'}”当前不可编辑")
            elif name and unmatched_group:
                unknown.append(f"无法确认商品规格是否对应抖店必填规格“{name}”")
            elif name:
                invalid.append(f"缺少抖店必填规格“{name}”")
            else:
                unknown.append("抖店必填规格无法识别")
    return {"schemaVersion": 1, "categoryId": category_id,
            "status": "invalid" if invalid else "unknown" if unknown else "verified",
            "dimensions": dimensions}, invalid, unknown
