"""Interpret shop/category SKU definitions without modifying a product package.

The rule data comes from the platform response, not from product values.  The
returned snapshot is a private conversion plan; callers must never save it as
the source product merely because a check was run.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
import math
import re
from typing import Any


_ALIASES = {"颜色": "颜色分类", "容量": "总容量", "尺码": "尺码大小"}
_MAX_SAFE_INTEGER = 9007199254740991
_UNSAFE_TEXT = re.compile(r"https?://|pdc_[A-Za-z0-9_-]+|Bearer\s+|\b(?:cookie|token|authorization)\s*[:=]", re.I)


def sanitize_product_rule(raw: Any) -> dict:
    """Keep only bounded rule definitions, never headers, credentials or product values."""
    if not isinstance(raw, dict) or not isinstance(raw.get("productSpecRule"), dict):
        raise ValueError("平台未返回销售规格规则")
    try:
        if len(json.dumps(raw["productSpecRule"], ensure_ascii=False, allow_nan=False).encode("utf-8")) > 4 * 1024 * 1024:
            raise ValueError("销售规格规则过大")
    except (TypeError, OverflowError, UnicodeError):
        raise ValueError("销售规格规则无效") from None

    def scalar(value):
        if value is None or type(value) is bool:
            return value
        if isinstance(value, int):
            return value if abs(value) <= _MAX_SAFE_INTEGER else None
        if isinstance(value, float):
            return value if math.isfinite(value) and abs(value) <= _MAX_SAFE_INTEGER else None
        if not isinstance(value, str) or len(value) > 200 or _UNSAFE_TEXT.search(value) or any(ord(c) < 32 for c in value):
            return None
        return value

    def fields(obj, names):
        return {name: scalar(obj[name]) for name in names if name in obj}

    def bounded(value, limit):
        if not isinstance(value, list):
            return None
        if len(value) > limit:
            raise ValueError("销售规格规则过大")
        return value

    def unit(value):
        return fields(value, ("unitId", "unitName")) if isinstance(value, dict) else None

    def module(value):
        if not isinstance(value, dict):
            return None
        out = fields(value, ("moduleId", "inputType", "prefix", "suffix"))
        if "units" in value:
            units = bounded(value["units"], 200)
            out["units"] = [unit(item) for item in units] if units is not None else None
        if "validateRule" in value:
            rule = value["validateRule"]
            out["validateRule"] = fields(rule, ("dataType", "min", "max", "precision")) if isinstance(rule, dict) else None
        return out

    def template(value):
        if not isinstance(value, dict):
            return None
        out = fields(value, ("templateId",))
        if "valueModules" in value:
            modules = bounded(value["valueModules"], 20)
            out["valueModules"] = [module(item) for item in modules] if modules is not None else None
        return out

    def field(value):
        if not isinstance(value, dict):
            return None
        out = fields(value, ("sellPropertyId", "sellPropertyName", "required", "supportDiy", "supportRemark",
                             "needPagingQueryValue"))
        if "propertyValues" in value:
            options = bounded(value["propertyValues"], 20000)
            out["propertyValues"] = [fields(item, ("sellPropertyValueId", "sellPropertyValueName"))
                                     if isinstance(item, dict) else None for item in options] if options is not None else None
        if "measureTemplates" in value:
            templates = bounded(value["measureTemplates"], 100)
            out["measureTemplates"] = [template(item) for item in templates] if templates is not None else None
        return out

    source = raw["productSpecRule"]
    result = fields(source, ("skuStandardization", "supportPropertyDiy", "maxSpecNumLimit", "specCombinationLimit"))
    if "requiredSpecDetails" in source:
        details = bounded(source["requiredSpecDetails"], 100)
        result["requiredSpecDetails"] = [field(item) for item in details] if details is not None else None
    return {"productSpecRule": result}


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _clean(value: Any) -> str:
    return re.sub(r"\s*[|^,]+\s*", "/", _text(value)).strip("/")


def _name(value: Any) -> str:
    return _clean(value).split("（", 1)[0]


def _valid_id(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return False
    if isinstance(value, int) and abs(value) > _MAX_SAFE_INTEGER:
        return False
    return bool(re.fullmatch(r"[1-9]\d{0,29}", str(value)))


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _measurement(value: Any, field: dict) -> dict | None:
    matches = []
    for template in _list(field.get("measureTemplates")):
        if not isinstance(template, dict):
            continue
        modules = _list(template.get("valueModules"))
        if (not modules or not _text(template.get("templateId")) or
                any(not isinstance(module, dict) or not _text(module.get("moduleId")) or
                    (module.get("inputType") and module["inputType"] != "input") for module in modules)):
            continue
        pattern, valid = r"^\s*", True
        for module in modules:
            units = _list(module.get("units"))
            if any(not isinstance(unit, dict) or not _text(unit.get("unitName")) or
                   not _text(unit.get("unitId")) for unit in units):
                valid = False
                break
            pattern += re.escape(_text(module.get("prefix"))) + r"\s*(\d+(?:\.\d+)?)\s*"
            if units:
                names = sorted((_text(unit["unitName"]) for unit in units), key=len, reverse=True)
                pattern += "(" + "|".join(re.escape(name) for name in names) + r")\s*"
            pattern += re.escape(_text(module.get("suffix"))) + r"\s*"
        parsed = re.fullmatch(pattern + "$", _clean(value), flags=re.I) if valid else None
        if not parsed:
            continue
        position, result = 0, []
        for module in modules:
            unit_value = parsed.group(position + 1)
            position += 1
            units = _list(module.get("units"))
            unit_name = parsed.group(position + 1) if units else ""
            position += bool(units)
            unit = next((item for item in units if _text(item["unitName"]).lower() == unit_name.lower()), None)
            number, validation = _number(unit_value), module.get("validateRule") or {}
            if not isinstance(validation, dict):
                valid = False
                break
            minimum, maximum, precision = (_number(validation.get(key)) for key in ("min", "max", "precision"))
            places = len(unit_value.partition(".")[2])
            if (number is None or (validation.get("dataType") == "integer" and number != number.to_integral_value()) or
                    (validation.get("min") is not None and (minimum is None or number < minimum)) or
                    (validation.get("max") is not None and (maximum is None or number > maximum)) or
                    (validation.get("precision") is not None and (precision is None or places > precision))):
                valid = False
                break
            item = {"moduleId": module["moduleId"],
                    "unit": {"label": _text(unit["unitName"]), "value": unit["unitId"]} if unit else None,
                    "unitValue": unit_value}
            for key in ("prefix", "suffix"):
                if _text(module.get(key)):
                    item[key] = _text(module[key])
            result.append(item)
        if valid:
            label = "".join(item.get("prefix", "") + item["unitValue"] +
                            (item["unit"]["label"] if item["unit"] else "") + item.get("suffix", "")
                            for item in result)
            matches.append({"info": {"templateId": template["templateId"], "moduleList": result}, "label": label})
    return matches[0] if len(matches) == 1 else None


def _generic_groups(snapshot: dict, fields: list[dict], restricted: bool) -> tuple[dict, list[dict]]:
    groups = _list(snapshot.get("specGroups"))
    if not restricted or not groups:
        return snapshot, []

    def exact(group):
        source = _name(group.get("name"))
        for candidate in (source, _ALIASES.get(source)):
            found = [field for field in fields if candidate and _text(field.get("sellPropertyName")) == candidate]
            if len(found) == 1:
                return found[0]
        return None

    mapped = [exact(group) for group in groups]
    claimed = {_text(field.get("sellPropertyName")) for field in mapped if field is not None}
    next_groups = list(groups)
    for index, group in enumerate(groups):
        if mapped[index] is not None or _name(group.get("name")) not in {"规格", "商品规格", "款式", "样式"}:
            continue
        values = _list(group.get("values"))
        if not values or any(not _text(value.get("name")) for value in values):
            continue
        available = [field for field in fields if _text(field.get("sellPropertyName")) not in claimed]
        measured = [field for field in available if _list(field.get("measureTemplates")) and
                    all(_measurement(value.get("name"), field) for value in values)]
        numeric_only = all(re.match(r"^\d", _clean(value.get("name"))) for value in values)
        candidates = measured
        if not candidates:
            candidates = []
            for field in available:
                if field.get("supportDiy") is not True or _list(field.get("measureTemplates")):
                    continue
                if numeric_only and any(_list(item.get("measureTemplates")) for item in available):
                    continue
                if "颜色" in _text(field.get("sellPropertyName")):
                    colors = [_text(item.get("sellPropertyValueName")) for item in _list(field.get("propertyValues"))
                              if isinstance(item, dict) and len(_text(item.get("sellPropertyValueName"))) >= 2 and
                              "其他" not in _text(item.get("sellPropertyValueName"))]
                    identified = sum(any(color in _text(value.get("name")) for color in colors) for value in values)
                    if not (identified == len(values) or (identified > 0 and any(_text(v.get("url")) for v in values))):
                        continue
                candidates.append(field)
        if len(candidates) != 1:
            continue
        field = candidates[0]
        mapped[index] = field
        claimed.add(_text(field.get("sellPropertyName")))
        next_groups[index] = {**group, "name": _text(field.get("sellPropertyName"))}

    unmapped = [index for index, field in enumerate(mapped) if field is None]
    if len(unmapped) != 1:
        return {**snapshot, "specGroups": next_groups}, []
    index = unmapped[0]
    group = groups[index]
    values, rows = _list(group.get("values")), _list(snapshot.get("skus"))
    note = _clean(values[0].get("name")) if values else ""
    destinations = [i for i, field in enumerate(mapped) if field is not None and
                    field.get("supportRemark") is True and field.get("supportDiy") is True and
                    not _list(field.get("measureTemplates"))]
    if (_name(group.get("name")) not in {"属性", "备注", "描述"} or len(values) != 1 or
            not _text(values[0].get("id")) or not note or len(note) > 18 or _text(values[0].get("url")) or
            len(destinations) != 1 or not rows or
            any(not isinstance(row.get("specIds"), list) or len(row["specIds"]) != len(groups) or
                str(row["specIds"][index]) != str(values[0]["id"]) for row in rows)):
        return {**snapshot, "specGroups": next_groups}, []
    destination = destinations[0]
    dest_values = _list(next_groups[destination].get("values"))
    if any(_text(value.get("labelNote")) for value in dest_values):
        return {**snapshot, "specGroups": next_groups}, []
    skus = [{**row, "specIds": [value for i, value in enumerate(row["specIds"]) if i != index]} for row in rows]
    if len({json.dumps(row["specIds"], ensure_ascii=False) for row in skus}) != len(skus):
        return {**snapshot, "specGroups": next_groups}, []
    next_index = destination - (1 if index < destination else 0)
    return ({**snapshot, "specGroups": [value for i, value in enumerate(next_groups) if i != index], "skus": skus},
            [{"index": next_index, "valueIndex": i, "note": note} for i in range(len(dest_values))])


def plan_sku_rules(snapshot: dict, product_rule: dict | None) -> dict:
    """Return a conservative per-shop rule result and a non-persistent plan."""
    snapshot = deepcopy(snapshot)
    rule = product_rule.get("productSpecRule") if isinstance(product_rule, dict) else None
    if not isinstance(rule, dict):
        return {"snapshot": snapshot, "issues": [], "unverified": ["平台未返回销售规格规则"],
                "measures": [], "notes": [], "standards": [], "dimensions": []}
    raw_fields = _list(rule.get("requiredSpecDetails"))
    fields = [field for field in raw_fields if isinstance(field, dict)]
    issues, unverified, measures, standards, dimensions, used = [], [], [], [], [], set()
    if not isinstance(rule.get("requiredSpecDetails"), list):
        unverified.append("平台未返回完整的销售规格字段")
    if type(rule.get("supportPropertyDiy")) is not bool:
        unverified.append("平台未返回规格类型的自定义规则")
    if len(fields) != len(raw_fields) or any(not _text(field.get("sellPropertyName")) or
                                              type(field.get("required")) is not bool for field in fields):
        unverified.append("平台未完整返回规格字段名称或必填规则")
    restricted = (rule.get("supportPropertyDiy") is False or
                  (rule.get("skuStandardization") is True and rule.get("supportPropertyDiy") is not True))
    snapshot, notes = _generic_groups(snapshot, fields, restricted)
    groups = _list(snapshot.get("specGroups"))
    if not groups:
        unverified.append("商品没有可核对的规格类型")
    maximum, max_rows = _number(rule.get("maxSpecNumLimit")), _number(rule.get("specCombinationLimit"))
    if maximum is not None and maximum > 0 and len(groups) > maximum:
        issues.append(f"规格维度 {len(groups)} 个，平台最多允许 {maximum} 个")
    if max_rows is not None and max_rows > 0 and len(_list(snapshot.get("skus"))) > max_rows:
        issues.append(f"SKU 数量 {len(snapshot['skus'])} 个，平台最多允许 {max_rows} 个")
    if restricted and not fields:
        unverified.append("平台未返回可用的标准规格字段")
    # 自定义维度和标准维度可共存。只对未匹配维度放行自定义，
    # 标准字段仍逐值校验，最后用 used 校验所有必填维度，和输入顺序无关。
    free_custom = (rule.get("supportPropertyDiy") is True and
                   isinstance(rule.get("requiredSpecDetails"), list) and len(fields) == len(raw_fields) and
                   all(_text(field.get("sellPropertyName")) and type(field.get("required")) is bool
                       for field in fields))
    adapted = []
    for index, group in enumerate(groups):
        source = _name(group.get("name"))
        values = _list(group.get("values"))
        if not values:
            unverified.append(f"规格“{source}”没有可核对的规格值")
        dimension = {"sourceName": source, "platformName": None, "platformId": None,
                     "required": None, "allowCustom": None,
                     "values": [{"name": _clean(value.get("name")), "status": "unknown", "optionId": None}
                                for value in values]}
        dimensions.append(dimension)
        matches = [field for field in fields if _text(field.get("sellPropertyName")) == source]
        if not matches and _ALIASES.get(source):
            matches = [field for field in fields if _text(field.get("sellPropertyName")) == _ALIASES[source]]
        if len(matches) != 1:
            if len(matches) > 1:
                unverified.append(f"规格“{source}”对应了多个平台字段")
            elif free_custom and source:
                if source in used:
                    issues.append(f"多个规格对应平台字段“{source}”")
                    adapted.append(group)
                    continue
                used.add(source)
                dimension.update(platformName=source, required=False, allowCustom=True)
                seen_values = set()
                for item in dimension["values"]:
                    label = item["name"]
                    if not label:
                        item["status"] = "invalid"
                        issues.append(f"“{source}”有未填写的规格值")
                    elif len(label) > 50:
                        item["status"] = "invalid"
                        issues.append(f"规格“{source}”的值超过平台 50 字限制")
                    elif label in seen_values:
                        item["status"] = "invalid"
                        issues.append(f"规格“{source}”转换后出现重复规格值")
                    else:
                        item["status"] = "custom"
                        seen_values.add(label)
            elif restricted and fields:
                issues.append(f"规格“{source}”无法对应平台标准字段")
            else:
                unverified.append(f"规格“{source}”的值规则未返回")
            adapted.append(group)
            continue
        field = matches[0]
        name = _text(field.get("sellPropertyName"))
        dimension.update(platformName=name,
                         platformId=str(field["sellPropertyId"]) if _valid_id(field.get("sellPropertyId")) else None,
                         required=field.get("required") if type(field.get("required")) is bool else None,
                         allowCustom=field.get("supportDiy") if type(field.get("supportDiy")) is bool else None)
        if name in used:
            issues.append(f"多个规格对应平台字段“{name}”")
            adapted.append(group)
            continue
        used.add(name)
        adapted_values, changed = list(values), False
        if _list(field.get("measureTemplates")):
            for value_index, value in enumerate(values):
                measured = _measurement(value.get("name"), field)
                if not measured:
                    unverified.append(f"“{name}”的值“{_clean(value.get('name'))}”无法确认平台数值和单位规则")
                else:
                    dimension["values"][value_index]["status"] = "measure"
                    measures.append({"index": index, "valueIndex": value_index, "info": measured["info"]})
                    if measured["label"] != _clean(value.get("name")):
                        adapted_values[value_index] = {**value, "name": measured["label"]}
                        changed = True
            if len({_clean(value.get("name")) for value in adapted_values}) != len(adapted_values):
                issues.append(f"“{name}”的数值转换后出现重复规格")
        else:
            raw_options = _list(field.get("propertyValues"))
            options = [option for option in raw_options if isinstance(option, dict)]
            complete = (field.get("needPagingQueryValue") is False and isinstance(field.get("propertyValues"), list) and
                        bool(options) and len(options) == len(raw_options) and
                        all(_text(option.get("sellPropertyValueName")) and _valid_id(option.get("sellPropertyValueId"))
                            for option in options))
            invalid = []
            for value_index, value in enumerate(values):
                label = _clean(value.get("name"))
                item = dimension["values"][value_index]
                if not label:
                    item["status"] = "invalid"
                    issues.append(f"“{name}”有未填写的规格值")
                    continue
                found = [option for option in options if _text(option.get("sellPropertyValueName")) == label]
                if len(found) == 1:
                    option_id = found[0].get("sellPropertyValueId")
                    if _valid_id(option_id):
                        standards.append({"index": index, "valueIndex": value_index, "id": option_id})
                        item.update(status="standard", optionId=str(option_id))
                    elif field.get("supportDiy") is True:
                        item["status"] = "custom"
                    else:
                        unverified.append(f"“{name}”的标准值“{label}”缺少有效的平台选项 ID")
                elif len(found) > 1:
                    unverified.append(f"“{name}”的标准值“{label}”对应多个平台选项")
                elif field.get("supportDiy") is True:
                    item["status"] = "custom"
                elif field.get("supportDiy") is False and complete:
                    item["status"] = "invalid"
                    invalid.append(label)
                else:
                    unverified.append(f"“{name}”的值“{label}”尚无法确认平台规则或完整选项")
            if invalid:
                issues.append(f"“{name}”有 {len(invalid)} 个值不在平台标准选项中：{'、'.join(invalid[:3])}")
        adapted.append(group if name == source and not changed else
                       {**group, "name": name, **({"values": adapted_values} if changed else {})})
    for field in fields:
        name = _text(field.get("sellPropertyName"))
        if field.get("required") is True and name and name not in used:
            issues.append(f"缺少平台必填规格“{name}”")
    return {"snapshot": {**snapshot, "specGroups": adapted}, "issues": list(dict.fromkeys(issues)),
            "unverified": list(dict.fromkeys(unverified)), "measures": measures, "notes": notes,
            "standards": standards, "dimensions": dimensions}


def sku_check_result(plan: dict, category_id: str) -> dict | None:
    if not re.fullmatch(r"[1-9]\d{0,29}", str(category_id)):
        return None
    status = "invalid" if plan["issues"] else "unknown" if plan["unverified"] else "verified"
    return {"schemaVersion": 1, "categoryId": str(category_id), "status": status,
            "dimensions": plan["dimensions"]}
