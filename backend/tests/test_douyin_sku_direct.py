"""The real schema shape is partial; unobserved examples are explicitly synthetic."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient

from app.core.security.access import require_api_access
from app.core.security.scoped_tokens import Principal
from app.main import create_application
from app.modules.category_lookup.api import get_central, get_lookup
from app.modules.category_lookup.cache import CategoryCache
from app.modules.prechecks.douyin_sku_rules import check_douyin_sku, describe_douyin_sku_rules, read_douyin_sku_rules
from app.modules.prechecks.worker_schema import read_worker_schema


def observed_shape_excerpt():
    # The category 1000008509 live response includes 791 size options. Only
    # these known IDs are reproduced here; other options are simulated below.
    return {"required": True, "available": True, "hidden": False,
        "additions": {"disable_add": True, "spec_limit": 3, "spec_single_limit": 200},
        "items": [
            {"required": True, "available": True, "hidden": False, "additions": {
                "cp_id": 2752, "name": "颜色分类", "support_diy": True, "ui_type": "cascader_multi_select",
                "property_values": [{"cp_id": 4471, "cpv_id": 7054, "value": "白色系", "is_leaf": False,
                    "children": [{"cp_id": 2752, "cpv_id": 35497, "value": "白色", "is_leaf": True}]}]}},
            {"required": True, "available": True, "hidden": False, "additions": {
                "cp_id": 4704, "name": "尺码大小", "ui_type": "cascader_multi_select",
                "property_values": [{"cp_id": 4705, "cpv_id": 231118, "value": "中国码", "is_leaf": False,
                    "children": [{"cp_id": 4704, "cpv_id": 12924, "value": "M", "is_leaf": True},
                                 {"cp_id": 4704, "cpv_id": 38314, "value": "均码", "is_leaf": True}]}]}}]}


def snapshot(size="均码"):
    return {"category": [{"id": "1000008509", "name": "围裙"}],
        "specGroups": [{"name": "颜色分类", "values": [{"id": "a", "name": "自己的颜色"}]},
                       {"name": "尺码大小", "values": [{"id": "b", "name": size}]}],
        "skus": [{"specIds": ["a", "b"], "price": "12"}]}


def observed_hat_rule_excerpt():
    # HuanYu and 水物语 returned the same shape for 服装/服装配饰/帽子
    # (1000003461): global custom types, an optional select for size, and the
    # explicit limits below. Only two of its 12 observed size values are kept.
    return {"required": True, "available": True, "hidden": False,
        "additions": {"support_diy": True, "spec_limit": 3, "spec_single_limit": 200,
            "spec_value_limit": 450, "spec_item_len_limit": 64, "spec_value_len_limit": 64},
        "items": [{"required": False, "available": True, "hidden": False, "additions": {
            "cp_id": 2989, "name": "尺码", "support_diy": True, "ui_type": "select",
            "property_values": [{"cp_id": 2989, "cpv_id": 38314, "value": "均码", "is_leaf": True},
                                {"cp_id": 2989, "cpv_id": 12924, "value": "M", "is_leaf": True}]}}]}


def custom_hat_snapshot():
    return {"category": [{"id": "1000003461", "name": "帽子"}],
        "specGroups": [{"name": "颜色", "values": [{"id": "red", "name": "红色"},
                                                     {"id": "blue", "name": "蓝色"}]},
                       {"name": "款式", "values": [{"id": "style", "name": "带护颈"}]}],
        "skus": [{"specIds": ["red", "style"], "price": "10"},
                 {"specIds": ["blue", "style"], "price": "12"}]}


def observed_empty_custom_rule_projection():
    # The real category response had no items or candidates, value=[], and
    # explicit custom-type limits. The device must omit value from the shared
    # projection and normalize absent items to an empty list.
    return {"required": True, "available": True, "hidden": False, "disabled": False,
        "items": [], "additions": {"support_diy": True, "spec_limit": 3, "spec_single_limit": 200,
            "spec_value_limit": 450, "spec_item_len_limit": 64, "spec_value_len_limit": 64}}


def observed_measure_sku_rule_excerpt():
    # Two authorized shops returned this control and template structure for
    # category 1000004722. Only two of the 12 real color options are included;
    # the product snapshot used below is synthetic.
    return {"required": True, "available": True, "hidden": False, "disabled": False,
        "additions": {"support_diy": True, "spec_limit": 3, "spec_single_limit": 200,
            "spec_value_limit": 450, "spec_item_len_limit": 64, "spec_value_len_limit": 64},
        "items": [
            {"required": True, "available": True, "hidden": False, "disabled": False, "additions": {
                "cp_id": 2752, "name": "颜色分类", "support_diy": True, "ui_type": "multi_select",
                "property_values": [{"cp_id": 2752, "cpv_id": 195474, "value": "透明色", "is_leaf": True},
                                    {"cp_id": 2752, "cpv_id": 5518, "value": "红色", "is_leaf": True}]}},
            {"required": True, "available": True, "hidden": False, "disabled": False, "additions": {
                "cp_id": 1359, "name": "件数", "support_diy": True, "ui_type": "measure",
                "has_measure_templates": True, "measure_templates": [{"template_id": 609, "display_name": "件数",
                    "value_modules": [{"module_id": 1318, "input_type": "input", "prefix": "", "prefix_id": 0,
                        "suffix": "", "suffix_id": 0, "extra": {"unit_rule_type": "不区分单位"},
                        "unit_linkage": None, "value_options": [], "value_required": True,
                        "unit_options": [{"label": "个", "value": 23}, {"label": "只", "value": 28},
                                         {"label": "片", "value": 112}, {"label": "瓶", "value": 118},
                                         {"label": "对", "value": 208}],
                        "validate_rule": {"data_type": "", "min": 1, "max": 1000, "precision": 0,
                                          "unit_rules": [], "time_format": ""}}]}]}}]}


def test_real_multiselect_and_measure_template_check_without_changing_product():
    rule = observed_measure_sku_rule_excerpt()
    product = {"specGroups": [{"name": "颜色分类", "values": [{"id": "a", "name": "红色"},
                                                               {"id": "b", "name": "测试自定义颜色"}]},
                              {"name": "件数", "values": [{"id": "c", "name": "1个"},
                                                         {"id": "d", "name": "2个"},
                                                         {"id": "e", "name": "3个"}]}]}
    before = deepcopy((product, rule))
    result, invalid, unknown = check_douyin_sku(product, "1000004722", rule)
    assert (product, rule) == before
    assert result["status"] == "verified" and not invalid and not unknown
    assert [item["status"] for item in result["dimensions"][0]["values"]] == ["standard", "custom"]
    assert [item["status"] for item in result["dimensions"][1]["values"]] == ["measure"] * 3
    guidance = describe_douyin_sku_rules(rule)
    template = guidance["dimensions"][1]["measureTemplates"][0]
    module = template["modules"][0]
    assert (template["id"], module["id"], module["dataType"]) == ("609", "1318", "")
    assert (module["minimum"], module["maximum"], module["precision"]) == (1, 1000, 0)
    assert module["unitRuleType"] == "不区分单位"
    assert {"label": "个", "value": "23"} in module["units"]


def test_measure_values_never_pass_without_explicit_supported_template_and_bounds():
    product = {"specGroups": [{"name": "颜色分类", "values": [{"id": "a", "name": "测试色"}]},
                              {"name": "件数", "values": [{"id": "b", "name": "1个"}]}]}
    for change in ("legacy", "linkage", "unit_rules", "missing_max", "missing_precision", "blank_fraction",
                   "unknown_unit", "out_of_range", "fraction", "missing_field_flag", "unknown_extra", "time_format"):
        rule = observed_measure_sku_rule_excerpt()
        field = rule["items"][1]
        module = field["additions"]["measure_templates"][0]["value_modules"][0]
        if change == "legacy":
            del field["additions"]["measure_templates"]
        elif change == "linkage":
            module["unit_linkage"] = {"present": True}
        elif change == "unit_rules":
            module["validate_rule"]["unit_rules"] = [{"present": True}]
        elif change == "missing_max":
            del module["validate_rule"]["max"]
        elif change == "missing_precision":
            del module["validate_rule"]["precision"]
        elif change == "blank_fraction":
            module["validate_rule"]["precision"] = 1
        elif change == "missing_field_flag":
            del field["disabled"]
        elif change == "unknown_extra":
            module["extra"]["unknown_restriction"] = True
        elif change == "time_format":
            module["validate_rule"]["time_format"] = "yyyy-MM-dd"
        draft = deepcopy(product)
        if change == "unknown_unit":
            draft["specGroups"][1]["values"][0]["name"] = "1盒"
        elif change == "out_of_range":
            draft["specGroups"][1]["values"][0]["name"] = "1001个"
        elif change == "fraction":
            draft["specGroups"][1]["values"][0]["name"] = "1.5个"
        result, invalid, unknown = check_douyin_sku(draft, "1000004722", rule)
        assert result["status"] == "unknown" and not invalid and unknown, change


def test_multiselect_never_infers_custom_permission_and_unsafe_templates_are_omitted():
    rule = observed_measure_sku_rule_excerpt()
    del rule["items"][0]["additions"]["support_diy"]
    product = {"specGroups": [{"name": "颜色分类", "values": [{"name": "没有确认的颜色"}]},
                              {"name": "件数", "values": [{"name": "1个"}]}]}
    result, _, unknown = check_douyin_sku(product, "1000004722", rule)
    assert result["status"] == "unknown" and unknown
    rule = observed_measure_sku_rule_excerpt()
    del rule["items"][0]["available"]
    result, _, unknown = check_douyin_sku(product, "1000004722", rule)
    assert result["status"] == "unknown" and unknown
    rule["items"][1]["additions"]["measure_templates"][0]["value_modules"][0]["unit_options"].append(
        {"label": "https://invalid.example", "value": 999})
    clean = read_douyin_sku_rules(rule)
    assert clean is not None
    assert clean["items"][1]["additions"]["has_measure_templates"] is True
    assert "measure_templates" not in clean["items"][1]["additions"]


def test_empty_custom_type_projection_checks_multiple_product_shapes_without_editing():
    rule = observed_empty_custom_rule_projection()
    for name, count in (("颜色分类", 14), ("规格", 6)):
        product = {"specGroups": [{"name": name, "values": [
            {"id": f"local-{n}", "name": f"测试规格{n}"} for n in range(count)]}]}
        before = deepcopy((product, rule))
        result, invalid, unknown = check_douyin_sku(product, "1000010088", rule)
        assert (product, rule) == before
        assert result["status"] == "verified" and not invalid and not unknown
        assert result["dimensions"][0]["allowCustom"] is True
        assert len(result["dimensions"][0]["values"]) == count
        assert all(v["status"] == "custom" and v["optionId"] is None for v in result["dimensions"][0]["values"])
    guidance = describe_douyin_sku_rules(rule)
    assert guidance["customTypeAllowed"] is True and guidance["customTypeCheckable"] is True
    assert guidance["dimensions"] == []  # no platform options were invented


def test_empty_custom_type_projection_never_infers_missing_permission_or_limits():
    product = {"specGroups": [{"name": "规格", "values": [{"name": "样例"}]}]}
    for key, value in (("support_diy", False), ("support_diy", None),
                       ("spec_limit", None), ("spec_value_len_limit", None)):
        rule = observed_empty_custom_rule_projection()
        rule["additions"][key] = value
        result, invalid, unknown = check_douyin_sku(product, "1000010088", rule)
        assert result["status"] == "unknown" and unknown and not invalid
    result, invalid, unknown = check_douyin_sku(product, "1000010088", None)
    assert result["status"] == "unknown" and unknown and not invalid


def test_real_hat_shape_recognizes_custom_types_without_altering_skus():
    product, rule = custom_hat_snapshot(), observed_hat_rule_excerpt()
    before = deepcopy((product, rule))
    result, invalid, unknown = check_douyin_sku(product, "1000003461", rule)
    assert (product, rule) == before
    assert result["status"] == "verified" and not invalid and not unknown
    assert [dimension["platformName"] for dimension in result["dimensions"]] == ["颜色", "款式"]
    assert all(dimension["allowCustom"] is True for dimension in result["dimensions"])
    assert all(value["status"] == "custom" and value["optionId"] is None
               for dimension in result["dimensions"] for value in dimension["values"])


def test_custom_types_require_explicit_permission_and_unambiguous_rules():
    product, rule = custom_hat_snapshot(), observed_hat_rule_excerpt()
    for change in ({"support_diy": False}, {"support_diy": None}, {"disable_add": True},
                   {"spec_value_len_limit": None}):
        candidate = deepcopy(rule)
        candidate["additions"].update(change)
        result, _, unknown = check_douyin_sku(product, "1000003461", candidate)
        assert result["status"] == "unknown" and unknown
    candidate = deepcopy(rule)
    candidate["items"].append({"required": False, "hidden": True, "additions": {
        "name": "颜色", "ui_type": "select", "support_diy": False}})
    result, _, unknown = check_douyin_sku(product, "1000003461", candidate)
    assert result["status"] == "unknown" and unknown
    candidate = deepcopy(rule)
    candidate["items"][0]["required"] = True
    result, invalid, _ = check_douyin_sku(product, "1000003461", candidate)
    assert result["status"] == "invalid" and any("尺码" in issue for issue in invalid)
    candidate = deepcopy(rule)
    candidate["items"][0].pop("required")
    result, _, unknown = check_douyin_sku(product, "1000003461", candidate)
    assert result["status"] == "unknown" and unknown


def test_custom_type_and_value_limits_match_observed_platform_constraints():
    product, rule = custom_hat_snapshot(), observed_hat_rule_excerpt()
    product["specGroups"][0]["values"][0]["name"] = "😀" * 33  # 66 UTF-16 units, limit 64
    result, invalid, _ = check_douyin_sku(product, "1000003461", rule)
    assert result["status"] == "invalid" and any("64" in issue for issue in invalid)
    product = custom_hat_snapshot()
    rule["additions"]["spec_value_limit"] = 1
    result, invalid, _ = check_douyin_sku(product, "1000003461", rule)
    assert result["status"] == "invalid" and any("1" in issue for issue in invalid)
    product, rule = custom_hat_snapshot(), observed_hat_rule_excerpt()
    product["specGroups"][0]["values"][1]["name"] = "红色"
    result, invalid, _ = check_douyin_sku(product, "1000003461", rule)
    assert result["status"] == "invalid" and any("重复" in issue for issue in invalid)


def test_optional_select_uses_real_platform_options_and_custom_setting():
    product, rule = custom_hat_snapshot(), observed_hat_rule_excerpt()
    product["specGroups"][1] = {"name": "尺码", "values": [{"id": "s", "name": "均码"}]}
    result, invalid, unknown = check_douyin_sku(product, "1000003461", rule)
    assert result["status"] == "verified" and not invalid and not unknown
    assert result["dimensions"][1]["values"][0]["optionId"] == "38314"
    # This branch is synthetic: the excerpt above intentionally contains only
    # two real options and must not imply the live platform has only two.
    rule["items"][0]["additions"]["support_diy"] = False
    product["specGroups"][1]["values"][0]["name"] = "无此尺码"
    result, invalid, unknown = check_douyin_sku(product, "1000003461", rule)
    assert result["status"] == "invalid" and invalid and not unknown


def test_guidance_does_not_claim_unknown_or_disabled_rules_are_allowed():
    rule = observed_hat_rule_excerpt()
    rule["disabled"] = "unknown"
    assert describe_douyin_sku_rules(rule)["customTypeAllowed"] is None
    rule = observed_hat_rule_excerpt()
    rule["disabled"] = True
    assert describe_douyin_sku_rules(rule)["customTypeAllowed"] is False
    rule = observed_hat_rule_excerpt()
    rule["items"][0]["disabled"] = "unknown"
    assert describe_douyin_sku_rules(rule)["dimensions"][0]["enabled"] is None
    assert describe_douyin_sku_rules(rule)["customTypeCheckable"] is False
    rule = observed_hat_rule_excerpt()
    rule["items"][0]["additions"]["property_values"].append(
        {"cp_id": 2989, "cpv_id": 999, "value": "均码", "is_leaf": True})
    assert describe_douyin_sku_rules(rule)["dimensions"][0]["optionsComplete"] is False


def test_guidance_exposes_large_returned_option_sets_without_truncating():
    rule = observed_hat_rule_excerpt()
    rule["items"][0]["additions"]["property_values"] = [
        {"cp_id": 2989, "cpv_id": number + 1, "value": f"规格{number}", "is_leaf": True}
        for number in range(1001)]
    detail = describe_douyin_sku_rules(rule)["dimensions"][0]
    assert detail["optionsTreeWellFormed"] is True and detail["optionsComplete"] is None
    assert len(detail["options"]) == 1001


def test_real_shape_known_standard_and_custom_are_read_only():
    product, rule = snapshot(), observed_shape_excerpt()
    before = deepcopy((product, rule))
    result, problems, unknown = check_douyin_sku(product, "1000008509", rule)
    assert (product, rule) == before
    assert not problems and not unknown and result["status"] == "verified"
    assert result["dimensions"][0]["values"][0]["status"] == "custom"
    assert result["dimensions"][1]["values"][0] == {"name": "均码", "status": "standard", "optionId": "38314"}


def test_collector_dimension_count_suffix_matches_without_editing_product():
    product, rule = snapshot(), observed_shape_excerpt()
    product["specGroups"][0]["name"] = "颜色分类（12）"
    product["specGroups"][1]["name"] = "尺码大小 (2)"
    before = deepcopy(product)
    result, problems, unknown = check_douyin_sku(product, "1000008509", rule)
    assert product == before
    assert not problems and not unknown and result["status"] == "verified"
    assert result["dimensions"][0]["sourceName"] == "颜色分类（12）"
    assert result["dimensions"][0]["platformName"] == "颜色分类"


def test_exact_platform_name_wins_and_unknown_groups_do_not_fake_missing():
    product, rule = snapshot(), observed_shape_excerpt()
    product["specGroups"][0]["name"] = "颜色分类（12）"
    exact = deepcopy(rule["items"][0])
    exact["required"] = False
    exact["additions"]["name"] = "颜色分类（12）"
    rule["items"].append(exact)
    result, _, _ = check_douyin_sku(product, "1000008509", rule)
    assert result["dimensions"][0]["platformName"] == "颜色分类（12）"

    product = snapshot()
    product["specGroups"][0]["name"] = "无法识别的规格"
    result, problems, unknown = check_douyin_sku(product, "1000008509", observed_shape_excerpt())
    assert result["status"] == "unknown" and unknown
    assert not any("缺少抖店必填规格“颜色分类”" in issue for issue in problems)


def test_duplicate_source_groups_cannot_both_claim_one_platform_dimension():
    product = snapshot()
    duplicate = deepcopy(product["specGroups"][0])
    duplicate["name"] = "颜色分类（2）"
    product["specGroups"].append(duplicate)
    result, problems, unknown = check_douyin_sku(product, "1000008509", observed_shape_excerpt())
    assert result["status"] == "unknown" and unknown and not problems


def test_synthetic_complete_and_incomplete_options_do_not_false_pass():
    rule = observed_shape_excerpt()
    result, invalid, unknown = check_douyin_sku(snapshot("测试无此码"), "1000008509", rule)
    assert result["status"] == "invalid" and invalid and not unknown
    rule["items"][1]["additions"]["property_values"][0].pop("children")
    result, invalid, unknown = check_douyin_sku(snapshot("测试无此码"), "1000008509", rule)
    assert result["status"] == "unknown" and unknown and not invalid
    result, invalid, unknown = check_douyin_sku(snapshot(), "1000008509", None)
    assert result["status"] == "unknown" and unknown and not invalid


def test_ambiguous_option_and_unknown_controls_are_not_rejected_as_platform_errors():
    rule = observed_shape_excerpt()
    children = rule["items"][1]["additions"]["property_values"][0]["children"]
    children.append({"cp_id": 4704, "cpv_id": 998, "value": "均码", "is_leaf": True})
    result, invalid, unknown = check_douyin_sku(snapshot(), "1000008509", rule)
    assert result["status"] == "unknown" and unknown and not invalid
    rule["items"][1]["additions"]["ui_type"] = "new_platform_control"
    result, invalid, unknown = check_douyin_sku(snapshot("其他"), "1000008509", rule)
    assert result["status"] == "unknown" and unknown and not invalid
    result, invalid, unknown = check_douyin_sku(snapshot("M"), "1000008509", rule)
    assert result["status"] == "unknown" and unknown and not invalid


def test_mismatched_option_dimension_cannot_be_treated_as_a_standard_value():
    rule = observed_shape_excerpt()
    rule["items"][1]["additions"]["property_values"][0]["children"][1]["cp_id"] = 9999
    result, invalid, unknown = check_douyin_sku(snapshot(), "1000008509", rule)
    assert result["status"] == "unknown" and unknown and not invalid


def test_disabled_platform_values_and_dimensions_are_not_treated_as_valid():
    rule = observed_shape_excerpt()
    rule["items"][1]["additions"]["property_values"][0]["children"][1]["disabled"] = True
    result, invalid, unknown = check_douyin_sku(snapshot(), "1000008509", rule)
    assert result["status"] == "unknown" and unknown and not invalid
    rule = observed_shape_excerpt()
    rule["items"][1]["disabled"] = True
    result, invalid, unknown = check_douyin_sku(snapshot(), "1000008509", rule)
    assert result["status"] == "unknown" and unknown and not invalid
    rule = observed_shape_excerpt()
    rule["items"][1]["additions"]["property_values"][0]["disabled"] = True
    result, invalid, unknown = check_douyin_sku(snapshot(), "1000008509", rule)
    assert result["status"] == "unknown" and unknown and not invalid


def test_real_generic_candidate_shape_allows_custom_value_without_renaming_original():
    rule = {"required": True, "available": True, "hidden": False, "items": [], "additions": {
        "support_diy": True, "spec_limit": 3, "spec_candidate_rules": [
            {"id": "20000", "required": False, "available": True, "hidden": False,
             "additions": {"name": "颜色", "support_diy": True, "ui_type": "text", "is_default": False}}]}}
    product = {"specGroups": [{"name": "颜色分类", "values": [{"name": "花纹款"}]}]}
    before = deepcopy(product)
    result, invalid, unknown = check_douyin_sku(product, "1000010090", rule)
    assert result["status"] == "verified" and not invalid and not unknown and product == before
    assert result["dimensions"][0]["platformName"] == "颜色"
    assert result["dimensions"][0]["values"][0]["status"] == "custom"


def test_receiver_rejects_product_or_private_fields_and_never_truncates_synthetic_tree():
    rule = observed_shape_excerpt()
    rule["value"] = [{"name": "private-product-data"}]
    assert read_douyin_sku_rules(rule) is None
    rule.pop("value")
    rule["items"][1]["additions"]["property_values"] = [
        {"cp_id": 4704, "cpv_id": index + 1, "value": str(index), "is_leaf": True} for index in range(1001)]
    assert len(read_douyin_sku_rules(rule)["items"][1]["additions"]["property_values"]) == 1001
    rule["items"][1]["additions"]["property_values"][0]["cookie"] = "private"
    assert read_douyin_sku_rules(rule) is None


def test_cache_fences_out_of_order_results_and_separates_shops(tmp_path):
    cache, category = CategoryCache(tmp_path / "category.sqlite3"), "1000008509"
    old, new = observed_shape_excerpt(), observed_shape_excerpt()
    new["items"][0]["additions"]["support_diy"] = False
    assert cache.reserve_douyin_sku(category, "old", 1) == 1
    assert cache.reserve_douyin_sku(category, "new", 1) == 2
    assert cache.reserve_douyin_sku(category, "old", 1) == 1
    assert cache.put_douyin_sku("shop-a", category, "new", 1, new)
    assert not cache.put_douyin_sku("shop-a", category, "old", 1, old)
    assert cache.get("douyin_sku_rule_v1", "shop-a", category)["rule"] == new
    assert cache.put_douyin_sku("shop-b", category, "old", 1, old)
    assert len(cache.fresh_douyin_sku_rules(category)) == 2
    assert not cache.put_douyin_sku("shop-a", category, "not-reserved", 1, old)


def test_old_and_new_envelopes_share_attribute_parser():
    envelope = {"kind": "douyin.category_schema", "category_id": "1000008509", "device_id": "d",
        "local_shop_id": "l", "platform_shop_id": "p", "http_status": 200, "platform_code": 0,
        "items": [{"id": "1", "label": "品牌", "required": True}]}
    old = read_worker_schema(envelope, expected_category_id="1000008509")
    new = read_worker_schema({**envelope, "sku_rules": observed_shape_excerpt()}, expected_category_id="1000008509")
    assert old == new


def test_ai_reads_direct_rules_and_cache_miss_fetches_once(tmp_path):
    path = tmp_path / "category.sqlite3"
    settings = SimpleNamespace(category_cache_file=path, sku_rule_precheck_enabled=True)
    cache, calls, rule = CategoryCache(path), [], observed_shape_excerpt()

    def fetch(body, response, central, lookup):
        calls.append(body.categoryId)
        cache.reserve_douyin_sku(body.categoryId, "lookup:test", len(calls))
        cache.put_douyin_sku("shop-a", body.categoryId, "lookup:test", len(calls), rule)
        return SimpleNamespace(shopId="shop-a")

    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("test", frozenset({"category.read"}))
    app.dependency_overrides[get_central] = lambda: None
    app.dependency_overrides[get_lookup] = lambda: SimpleNamespace(settings=settings)
    with patch("app.modules.prechecks.sku_rules_api.schema_auto", side_effect=fetch), \
         patch("app.modules.prechecks.sku_rules_api._shops", return_value=[SimpleNamespace(shop_id="shop-a")]), TestClient(app) as client:
        first = client.post("/api/v1/sku-rules/douyin/category", json={"categoryId": "1000008509"})
        second = client.post("/api/v1/sku-rules/douyin/category", json={"categoryId": "1000008509"})
        assert first.status_code == 200 and first.json()["fromCache"] is False
        assert second.status_code == 200 and second.json()["fromCache"] is True
        assert first.json()["rule"] == second.json()["rule"] == rule
        assert calls == ["1000008509"]
        settings.sku_rule_precheck_enabled = False
        assert client.post("/api/v1/sku-rules/douyin/category", json={"categoryId": "1000008509"}).json()["status"] == "disabled"


def test_ai_hat_rule_response_explains_custom_types_and_actual_select_options(tmp_path):
    path = tmp_path / "category.sqlite3"
    settings = SimpleNamespace(category_cache_file=path, sku_rule_precheck_enabled=True)
    cache, rule = CategoryCache(path), observed_hat_rule_excerpt()
    shop = "12345678-1234-4234-8234-123456789010"
    cache.reserve_douyin_sku("1000003461", "hat", 1)
    assert cache.put_douyin_sku(shop, "1000003461", "hat", 1, rule)
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("test", frozenset({"category.read"}))
    app.dependency_overrides[get_central] = lambda: None
    app.dependency_overrides[get_lookup] = lambda: SimpleNamespace(settings=settings)
    with patch("app.modules.prechecks.sku_rules_api._shops", return_value=[SimpleNamespace(shop_id=UUID(shop))]), TestClient(app) as client:
        response = client.post("/api/v1/sku-rules/douyin/category", json={"categoryId": "1000003461", "shopId": shop})
    assert response.status_code == 200
    data = response.json()
    assert data["rule"] == rule  # existing callers retain the original complete tree
    assert data["guidance"]["customTypeAllowed"] is True
    assert data["guidance"]["customTypeValueMode"] == "text"
    assert data["guidance"]["customTypeCheckable"] is True
    assert data["guidance"]["listedTypeRulesTakePrecedence"] is True
    assert data["guidance"]["limits"]["maxSpecTypes"] == 3
    dimension = data["guidance"]["dimensions"][0]
    assert dimension["name"] == "尺码" and dimension["required"] is False
    assert dimension["allowCustomValues"] is True
    assert {item["name"]: item["id"] for item in dimension["options"]} == {"均码": "38314", "M": "12924"}


def test_ai_reads_platform_measure_template_from_existing_shop_cache(tmp_path):
    path = tmp_path / "category.sqlite3"
    settings = SimpleNamespace(category_cache_file=path, sku_rule_precheck_enabled=True)
    cache = CategoryCache(path)
    shop, category = "12345678-1234-4234-8234-123456789010", "1000004722"
    rule = read_douyin_sku_rules(observed_measure_sku_rule_excerpt())
    cache.reserve_douyin_sku(category, "measure", 1)
    assert cache.put_douyin_sku(shop, category, "measure", 1, rule)
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("test", frozenset({"category.read"}))
    app.dependency_overrides[get_central] = lambda: None
    app.dependency_overrides[get_lookup] = lambda: SimpleNamespace(settings=settings)
    with patch("app.modules.prechecks.sku_rules_api._shops", return_value=[SimpleNamespace(shop_id=UUID(shop))]), TestClient(app) as client:
        response = client.post("/api/v1/sku-rules/douyin/category", json={"categoryId": category, "shopId": shop})
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "available" and data["fromCache"] is True
    dimensions = {item["name"]: item for item in data["guidance"]["dimensions"]}
    assert dimensions["颜色分类"]["allowCustomValues"] is True
    module = dimensions["件数"]["measureTemplates"][0]["modules"][0]
    assert (module["id"], module["minimum"], module["maximum"], module["precision"]) == ("1318", 1, 1000, 0)
    assert {"label": "个", "value": "23"} in module["units"]
    assert "1个" not in response.text  # rules never carry a product's selected value


def test_ai_request_for_one_shop_never_substitutes_another_shop(tmp_path):
    path = tmp_path / "category.sqlite3"
    settings = SimpleNamespace(category_cache_file=path, sku_rule_precheck_enabled=True)
    cache, rule = CategoryCache(path), observed_shape_excerpt()
    shop_a = "12345678-1234-4234-8234-123456789010"
    shop_b = "12345678-1234-4234-8234-123456789011"
    cache.reserve_douyin_sku("1000008509", "one", 1)
    assert cache.put_douyin_sku(shop_a, "1000008509", "one", 1, rule)
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("test", frozenset({"category.read"}))
    app.dependency_overrides[get_central] = lambda: None
    app.dependency_overrides[get_lookup] = lambda: SimpleNamespace(settings=settings)
    shops = [SimpleNamespace(shop_id=UUID(shop_a)), SimpleNamespace(shop_id=UUID(shop_b))]
    with patch("app.modules.prechecks.sku_rules_api.schema") as fetch, \
         patch("app.modules.prechecks.sku_rules_api._shops", return_value=shops), TestClient(app) as client:
        present = client.post("/api/v1/sku-rules/douyin/category", json={"categoryId": "1000008509", "shopId": shop_a})
        assert present.json()["status"] == "available" and present.json()["scope"] == "shop"
        assert present.json()["rule"] == rule and fetch.call_count == 0
        missing = client.post("/api/v1/sku-rules/douyin/category", json={"categoryId": "1000008509", "shopId": shop_b})
        assert missing.json()["status"] == "rule_missing" and "rule" not in missing.json()
        assert fetch.call_count == 1
        denied = client.post("/api/v1/sku-rules/douyin/category", json={"categoryId": "1000008509",
            "shopId": "12345678-1234-4234-8234-123456789012"})
        assert denied.status_code == 403
        assert fetch.call_count == 1


def test_refresh_without_new_sku_data_cannot_advertise_old_cache_as_latest(tmp_path):
    path = tmp_path / "category.sqlite3"
    settings = SimpleNamespace(category_cache_file=path, sku_rule_precheck_enabled=True)
    cache, rule = CategoryCache(path), observed_hat_rule_excerpt()
    category = "1000003461"
    shop = "12345678-1234-4234-8234-123456789010"
    cache.reserve_douyin_sku(category, "old", 1)
    assert cache.put_douyin_sku(shop, category, "old", 1, rule)
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("test", frozenset({"category.read"}))
    app.dependency_overrides[get_central] = lambda: None
    app.dependency_overrides[get_lookup] = lambda: SimpleNamespace(settings=settings)
    shops = [SimpleNamespace(shop_id=UUID(shop))]
    with patch("app.modules.prechecks.sku_rules_api.schema"), \
         patch("app.modules.prechecks.sku_rules_api._shops", return_value=shops), TestClient(app) as client:
        result = client.post("/api/v1/sku-rules/douyin/category", json={
            "categoryId": category, "shopId": shop, "refresh": True}).json()
        assert result == {"status": "rule_missing", "categoryId": category}
        cached = client.post("/api/v1/sku-rules/douyin/category", json={
            "categoryId": category, "shopId": shop}).json()
        assert cached["fromCache"] is True and cached["rule"] == rule

    def refreshed(body, response, central, lookup):
        cache.reserve_douyin_sku(category, "fresh", 1)
        assert cache.put_douyin_sku(shop, category, "fresh", 1, rule)

    with patch("app.modules.prechecks.sku_rules_api.schema", side_effect=refreshed), \
         patch("app.modules.prechecks.sku_rules_api._shops", return_value=shops), TestClient(app) as client:
        result = client.post("/api/v1/sku-rules/douyin/category", json={
            "categoryId": category, "shopId": shop, "refresh": True}).json()
        assert result["status"] == "available" and result["fromCache"] is False
        assert result["rule"] == rule  # an unchanged definition can still be newly fetched


def test_auto_refresh_requires_new_rule_from_the_selected_shop(tmp_path):
    path = tmp_path / "category.sqlite3"
    settings = SimpleNamespace(category_cache_file=path, sku_rule_precheck_enabled=True)
    cache, rule = CategoryCache(path), observed_hat_rule_excerpt()
    category = "1000003461"
    shop_a = "12345678-1234-4234-8234-123456789010"
    shop_b = "12345678-1234-4234-8234-123456789011"
    cache.reserve_douyin_sku(category, "old", 1)
    assert cache.put_douyin_sku(shop_a, category, "old", 1, rule)
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("test", frozenset({"category.read"}))
    app.dependency_overrides[get_central] = lambda: None
    app.dependency_overrides[get_lookup] = lambda: SimpleNamespace(settings=settings)
    shops = [SimpleNamespace(shop_id=UUID(shop_a)), SimpleNamespace(shop_id=UUID(shop_b))]
    with patch("app.modules.prechecks.sku_rules_api.schema_auto", return_value=SimpleNamespace(shopId=UUID(shop_b))), \
         patch("app.modules.prechecks.sku_rules_api._shops", return_value=shops), TestClient(app) as client:
        result = client.post("/api/v1/sku-rules/douyin/category", json={
            "categoryId": category, "refresh": True}).json()
        assert result == {"status": "rule_missing", "categoryId": category}


def test_capability_exposes_sku_check_only_when_enabled_and_precheck_authorized():
    from app.core.config import Settings
    from app.modules.products.api import capabilities

    settings = Settings(_env_file=None, auto_precheck_enabled=True, sku_rule_precheck_enabled=True)
    with patch("app.modules.products.api.get_settings", return_value=settings):
        assert capabilities(Principal("test", frozenset({"precheck.read", "precheck.run"}))).skuRulePrecheck is True
        assert capabilities(Principal("test", frozenset({"precheck.read"}))).skuRulePrecheck is False
        settings.sku_rule_precheck_enabled = False
        assert capabilities(Principal("test", frozenset({"precheck.read", "precheck.run"}))).skuRulePrecheck is False


def test_category_lookup_capability_stays_available_with_native_precheck_only():
    from app.core.config import Settings
    from app.modules.products.api import capabilities
    settings = Settings(_env_file=None, douyin_category_lookup_enabled=True, worker_precheck_enabled=False,
                        direct_worker_precheck_enabled=False, native_workstation_precheck_enabled=True)
    with patch("app.modules.products.api.get_settings", return_value=settings):
        assert capabilities(Principal("test", frozenset({"category.read"}))).categoryLookup is True
