"""Read and check category SKU rules from the existing Douyin schema request.

The projection deliberately contains category definitions only. It never
contains, or writes, product SKU values, image URLs or shop credentials.
"""
from __future__ import annotations

import json
import math
import re
from types import SimpleNamespace
from typing import Any

from app.modules.category_lookup.attribute_values import measure_valid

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
            result["additions"] = fields({k: v for k, v in addition.items()
                                          if k not in {"property_values", "measure_templates"}},
                {"cp_id", "name", "support_diy", "support_remark", "ui_type", "is_default", "has_measure_templates"})
            if "property_values" in addition:
                result["additions"]["property_values"] = options(addition["property_values"])
            if "measure_templates" in addition:
                # A malformed or unsupported template must not invalidate the
                # other SKU definitions or turn an unknown measure into a pass.
                result["additions"]["has_measure_templates"] = True
                templates = _sku_measure_templates(addition["measure_templates"])
                if templates is not None:
                    result["additions"]["measure_templates"] = templates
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


def _sku_measure_templates(value: Any) -> list[dict] | None:
    """Keep only an explicitly bounded single-number/unit platform template.

    Other template types remain unknown. In particular, a blank platform data
    type is not renamed: the real response can supply precise numeric bounds
    and zero decimal places while leaving that field blank.
    """
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        return None
    template = value[0]
    if set(template) - {"template_id", "display_name", "value_modules"}:
        return None
    template_id, name, modules = _id(template.get("template_id")), template.get("display_name"), template.get("value_modules")
    if not template_id or not _text(name) or not _scalar(name) or not isinstance(modules, list) or len(modules) != 1:
        return None
    module = modules[0]
    module_keys = {"module_id", "input_type", "validate_rule", "unit_linkage", "unit_options", "value_options",
                   "prefix", "prefix_id", "suffix", "suffix_id", "extra", "value_required", "required_tips",
                   "module_shading_words"}
    if not isinstance(module, dict) or set(module) - module_keys:
        return None
    module_id, rule, units = _id(module.get("module_id")), module.get("validate_rule"), module.get("unit_options")
    if (not module_id or module.get("input_type") != "input" or module.get("value_required") is not True
            or type(module.get("prefix_id")) is not int or module["prefix_id"] != 0
            or type(module.get("suffix_id")) is not int or module["suffix_id"] != 0
            or module.get("extra") != {"unit_rule_type": "不区分单位"}
            or "unit_linkage" not in module or module["unit_linkage"] not in (None, {})
            or module.get("value_options") != [] or not isinstance(rule, dict)
            or set(rule) - {"data_type", "unit_rules", "min", "max", "precision", "time_format"}
            or rule.get("time_format") != ""
            or "unit_rules" not in rule or rule["unit_rules"] not in (None, [])
            or rule.get("data_type") not in ("", "int", "float")
            or not isinstance(units, list) or not 0 < len(units) <= 100):
        return None
    prefix, suffix = module.get("prefix"), module.get("suffix")
    minimum, maximum, precision = rule.get("min"), rule.get("max"), rule.get("precision")
    if (not isinstance(prefix, str) or not _scalar(prefix) or not isinstance(suffix, str) or not _scalar(suffix)
            or any(type(v) not in (int, float) or (type(v) is int and abs(v) > 9007199254740991)
                   or (type(v) is float and not math.isfinite(v)) for v in (minimum, maximum))
            or minimum > maximum or type(precision) is not int or not 0 <= precision <= 12
            or (rule["data_type"] == "" and precision != 0)):
        return None
    clean_units, seen_names, seen_ids = [], set(), set()
    for unit in units:
        if not isinstance(unit, dict) or set(unit) != {"label", "value"}:
            return None
        label, unit_id = unit.get("label"), _id(unit.get("value"))
        if not _text(label) or not _scalar(label) or not unit_id or label in seen_names or unit_id in seen_ids:
            return None
        seen_names.add(label)
        seen_ids.add(unit_id)
        clean_units.append({"label": label, "value": unit_id})
    return [{"template_id": template_id, "display_name": name, "value_modules": [{
        "module_id": module_id, "input_type": "input", "prefix": prefix, "prefix_id": 0,
        "suffix": suffix, "suffix_id": 0, "extra": {"unit_rule_type": "不区分单位"},
        "value_required": True, "unit_linkage": None, "value_options": [], "unit_options": clean_units,
        "validate_rule": {"data_type": rule["data_type"], "min": minimum, "max": maximum,
                          "precision": precision, "unit_rules": [], "time_format": ""},
    }]}]


def _sku_measure_check(value: str, templates: Any) -> bool | None:
    templates = _sku_measure_templates(templates)
    if templates is None:
        return None
    module = templates[0]["value_modules"][0]
    rule = module["validate_rule"]
    normalized = SimpleNamespace(modules=[SimpleNamespace(
        prefix=module["prefix"], suffix=module["suffix"], required=True,
        units=[SimpleNamespace(label=unit["label"], value=unit["value"]) for unit in module["unit_options"]],
        dataType=rule["data_type"], minimum=rule["min"], maximum=rule["max"],
        precision=rule["precision"], unitRules=None,
    )])
    # A non-match does not establish that the platform rejected the value.
    return True if measure_valid(value, [normalized]) is True else None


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


def _custom_type_allowed(rule: dict) -> bool | None:
    """Interpret the global type switch separately from per-value controls."""
    if any(rule.get(key) is not None and type(rule[key]) is not bool for key in ("disabled", "available", "hidden")):
        return None
    if rule.get("disabled") is True or rule.get("available") is False or rule.get("hidden") is True:
        return False
    additions = rule.get("additions") or {}
    support, disabled = additions.get("support_diy"), additions.get("disable_add")
    if type(support) is not bool or (disabled is not None and type(disabled) is not bool):
        return None
    return support and not disabled


def _custom_type_limits(rule: dict) -> dict[str, int] | None:
    # For free-form types, validate the same explicit limits as the platform
    # form. Missing or malformed limits cannot establish a successful check.
    additions = rule.get("additions") or {}
    keys = ("spec_limit", "spec_single_limit", "spec_value_limit",
            "spec_item_len_limit", "spec_value_len_limit")
    values = {key: additions.get(key) for key in keys}
    if _custom_type_allowed(rule) is not True or any(type(value) is not int or value < 1 for value in values.values()):
        return None
    fields = [*rule["items"], *additions.get("spec_candidate_rules", [])]
    if any(field.get(key) is not None and type(field[key]) is not bool
           for field in fields for key in ("disabled", "available", "hidden")):
        return None
    if any(type(field.get("required")) is not bool for field in rule["items"]
           if field.get("hidden") is not True and field.get("available") is not False):
        return None
    if any(type(field.get("required")) is not bool or field["required"] is True
           for field in additions.get("spec_candidate_rules", [])
           if field.get("hidden") is not True and field.get("available") is not False):
        return None
    return values


def _js_length(value: str) -> int | None:
    try:
        return len(value.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        return None


def describe_douyin_sku_rules(value: Any) -> dict | None:
    """Expose the rule meaning and actual options to AI without product data."""
    rule = read_douyin_sku_rules(value)
    if rule is None:
        return None
    additions = rule["additions"]
    limits = {"maxSpecTypes": additions.get("spec_limit"),
              "maxValuesPerType": additions.get("spec_single_limit"),
              "maxSkuCombinations": additions.get("spec_value_limit"),
              "maxTypeNameLength": additions.get("spec_item_len_limit"),
              "maxValueNameLength": additions.get("spec_value_len_limit")}
    limits = {key: value if type(value) is int and value > 0 else None for key, value in limits.items()}
    fields = [*rule["items"], *additions.get("spec_candidate_rules", [])]
    dimensions = []
    for field in fields:
        if field.get("hidden") is True or field.get("available") is False:
            continue
        data = field["additions"]
        platform_id = _id(data.get("cp_id"))
        options, complete, _ = _options(data.get("property_values"), platform_id)
        custom = data.get("support_diy")
        allow_custom = custom if type(custom) is bool else None
        if allow_custom is None and custom is None and data.get("ui_type") in {"select", "cascader_multi_select"}:
            allow_custom = False
        field_flags_valid = all(field.get(key) is None or type(field[key]) is bool
                                for key in ("disabled", "available", "hidden"))
        tree_well_formed = complete and all(len(ids) == 1 for ids in options.values())
        dimension = {"name": _text(data.get("name")), "platformId": platform_id,
                           "required": field.get("required") if type(field.get("required")) is bool else None,
                           "enabled": field.get("disabled") is not True if field_flags_valid else None,
                           "uiType": data.get("ui_type"), "allowCustomValues": allow_custom,
                           # A complete-looking tree is not proof that the
                           # platform returned all pages. Its projection has no
                           # completeness marker; expose only what we know.
                           "optionsTreeWellFormed": tree_well_formed,
                           "optionsComplete": None if tree_well_formed else False,
                           "options": [{"id": option_id, "name": name} for name, ids in options.items()
                                       for option_id in sorted(ids, key=int)]}
        templates = _sku_measure_templates(data.get("measure_templates"))
        if templates is not None:
            template, module = templates[0], templates[0]["value_modules"][0]
            numeric = module["validate_rule"]
            dimension["measureTemplates"] = [{"id": template["template_id"], "name": template["display_name"],
                "modules": [{"id": module["module_id"], "inputType": module["input_type"],
                    "dataType": numeric["data_type"], "minimum": numeric["min"], "maximum": numeric["max"],
                    "precision": numeric["precision"], "required": module["value_required"],
                    "prefix": module["prefix"], "suffix": module["suffix"],
                    "unitRuleType": module["extra"]["unit_rule_type"], "units": module["unit_options"]}]}]
        dimensions.append(dimension)
    custom_types = _custom_type_allowed(rule)
    return {"customTypeAllowed": custom_types,
            "customTypeValueMode": "text" if custom_types is True else None,
            "customTypeCheckable": _custom_type_limits(rule) is not None,
            "listedTypeRulesTakePrecedence": True,
            "limits": limits, "dimensions": dimensions}


def check_douyin_sku(snapshot: dict, category_id: str, rules: Any) -> tuple[dict, list[str], list[str]]:
    """Return evidence and problems without changing the source product."""
    empty = {"schemaVersion": 1, "categoryId": category_id, "status": "unknown", "dimensions": []}
    rule = read_douyin_sku_rules(rules)
    if (rule is None or rule.get("disabled") is True or rule.get("available") is False or rule.get("hidden") is True
            or any(rule.get(key) is not None and type(rule[key]) is not bool for key in ("disabled", "available", "hidden"))
            or not isinstance(snapshot, dict)
            or not isinstance(snapshot.get("specGroups"), list)):
        return empty, [], ["抖店未返回可识别的 SKU 规则"]
    all_fields = [*rule["items"], *rule["additions"].get("spec_candidate_rules", [])]
    fields = [row for row in all_fields if row.get("hidden") is not True and row.get("available") is not False]
    hidden_fields = [row for row in all_fields if row.get("hidden") is True or row.get("available") is False]
    groups = snapshot["specGroups"]
    dimensions, invalid, unknown, matched = [], [], [], set()
    unmatched_group = False
    custom_limits = _custom_type_limits(rule)
    custom_types_seen, custom_names = False, set()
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
        # A disabled/hidden or ambiguous standard field must never be silently
        # treated as a new custom type.
        hidden_match = any(_spec_name(item["additions"].get("name")) in {
            canonical, _spec_name(name, strip_count=True)} for item in hidden_fields)
        # A product snapshot does not carry the platform's is_default marker;
        # do not infer that a possible default group is an ordinary custom type.
        is_custom_type = (field is None and not candidates and not hidden_match and name != "默认"
                          and custom_limits is not None)
        if field is None and not is_custom_type:
            unmatched_group = True
        addition = field["additions"] if field else {}
        platform_name = name if is_custom_type else _text(addition.get("name")) or None
        platform_id = _id(addition.get("cp_id"))
        required = False if is_custom_type else field.get("required") if field and type(field.get("required")) is bool else None
        support = addition.get("support_diy")
        allow = True if is_custom_type else support if type(support) is bool else None
        # The actual select/cascader component requires a platform option when
        # support_diy is absent; no inference is made for other control types.
        if allow is None and support is None and addition.get("ui_type") in {"select", "cascader_multi_select"}:
            allow = False
        if field:
            matched.add(id(field))
        options, complete, unavailable = _options(addition.get("property_values"), platform_id)
        ui_type = addition.get("ui_type")
        multiselect_flags = (ui_type != "multi_select" or (field is not None
            and field.get("available") is True and field.get("hidden") is False and field.get("disabled") is False
            and type(field.get("required")) is bool))
        known_ui = is_custom_type or (field is not None and field.get("disabled") is not True and multiselect_flags
                    and all(field.get(key) is None or type(field[key]) is bool for key in ("disabled", "available", "hidden"))
                    and ui_type in {"cascader_multi_select", "multi_select", "select", "text"})
        measure_templates = (addition.get("measure_templates") if field is not None
            and field.get("available") is True and field.get("hidden") is False and field.get("disabled") is False
            and type(field.get("required")) is bool and support is True and addition.get("ui_type") == "measure"
            else None)
        if addition.get("has_measure_templates"):
            complete, allow = False, None
        item = {"sourceName": name, "platformName": platform_name, "platformId": platform_id,
                "required": required, "allowCustom": allow, "values": []}
        if is_custom_type:
            custom_types_seen = True
            if name in custom_names:
                invalid.append(f"规格类型“{name}”重复")
            custom_names.add(name)
            name_length = _js_length(name)
            if name_length is None:
                unknown.append(f"规格类型“{name}”无法计算长度")
            elif name_length > custom_limits["spec_item_len_limit"]:
                invalid.append(f"规格类型“{name}”超过平台 {custom_limits['spec_item_len_limit']} 字限制")
        seen_values = set()
        if not values:
            unknown.append(f"{name}没有规格值")
        for entry in values:
            value = _text(entry.get("name")) if isinstance(entry, dict) else ""
            if not value or not _scalar(value):
                unknown.append(f"{name}包含无法识别的规格值")
                continue
            matches = options.get(value, set())
            option_id = next(iter(matches)) if len(matches) == 1 else None
            value_length = _js_length(value) if is_custom_type else None
            if is_custom_type and (value in seen_values or
                                   (value_length is not None and value_length > custom_limits["spec_value_len_limit"])):
                status, option_id = "invalid", None
            elif is_custom_type and value_length is None:
                status, option_id = "unknown", None
            elif (measure_templates is not None and addition.get("has_measure_templates")
                  and _sku_measure_check(value, measure_templates) is True):
                status, option_id = "measure", None
            elif not known_ui or value in unavailable or addition.get("has_measure_templates"):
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
            seen_values.add(value)
            if status == "invalid":
                if is_custom_type and value_length is not None and value_length > custom_limits["spec_value_len_limit"]:
                    invalid.append(f"{name}“{value}”超过平台 {custom_limits['spec_value_len_limit']} 字限制")
                elif is_custom_type:
                    invalid.append(f"{name}“{value}”规格值重复")
                else:
                    invalid.append(f"{name}“{value}”不在抖店允许的规格选项中")
            elif status == "unknown":
                unknown.append(f"{name}“{value}”的抖店规则未确认")
        dimensions.append(item)
    if custom_types_seen:
        if len(groups) > custom_limits["spec_limit"]:
            invalid.append(f"规格类型超过平台 {custom_limits['spec_limit']} 项限制")
        combinations = 1
        for group in groups:
            values = group.get("values") if isinstance(group, dict) else None
            if not isinstance(values, list) or not values:
                continue
            if len(values) > custom_limits["spec_single_limit"]:
                invalid.append(f"规格“{_text(group.get('name'))}”超过平台 {custom_limits['spec_single_limit']} 个规格值限制")
            combinations *= len(values)
        if combinations > custom_limits["spec_value_limit"]:
            invalid.append(f"SKU 组合超过平台 {custom_limits['spec_value_limit']} 个限制")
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
