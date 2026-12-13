"""Real platform shape and conservative behaviour for product SKU rules."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from app.core.security.access import require_api_access
from app.core.security.scoped_tokens import Principal
from app.main import create_application
from app.modules.category_lookup.cache import CategoryCache
from app.modules.prechecks.sku_rules_cache import cached_category_rule
from app.modules.prechecks.service import check_product
from app.modules.prechecks.listing_readiness import ListingSkuCheck
from app.modules.products.api import get_service

from app.modules.prechecks.sku_rules import plan_sku_rules, sku_check_result


def apron():
    return json.loads((Path(__file__).parent / "fixtures" / "douyin-apron-sku-rule-20261129.json").read_text(encoding="utf-8"))


def product(size="均码"):
    return {"category": [{"id": "1000008509", "name": "围裙"}],
            "specGroups": [{"name": "颜色分类", "values": [{"id": "c", "name": "花纹款", "url": ""}]},
                           {"name": "尺码大小", "values": [{"id": "s", "name": size, "url": ""}]}],
            "skus": [{"specIds": ["c", "s"], "price": "12", "stock": 1}]}


_PARITY = json.loads((Path(__file__).parent / "fixtures" / "sku-rules-parity.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _PARITY["fixtures"], ids=lambda case: case["name"])
def test_server_preserves_established_conversion_contract(case):
    plan = plan_sku_rules(case["input"], case["rule"])
    assert plan == case["plan"]
    assert sku_check_result(plan, "1000008509") == case["check"]


def test_real_apron_rule_is_read_only_and_identifies_real_option():
    source = product()
    before = deepcopy(source)
    result = plan_sku_rules(source, apron())
    assert source == before
    assert result["snapshot"]["category"] == before["category"]
    assert not result["issues"] and not result["unverified"]
    assert result["dimensions"][0]["allowCustom"] is True
    assert result["dimensions"][0]["values"][0]["status"] == "custom"
    assert result["dimensions"][1]["allowCustom"] is False
    assert result["dimensions"][1]["values"][0] == {"name": "均码", "status": "standard", "optionId": "38314"}
    assert sku_check_result(result, "1000008509")["status"] == "verified"


def test_incomplete_options_and_absent_rules_are_not_false_rejections_or_passes():
    rule = apron()
    # The checked-in response is an excerpt, so it must not be treated as a complete option list.
    rule["productSpecRule"]["requiredSpecDetails"][1]["needPagingQueryValue"] = True
    result = plan_sku_rules(product("加肥"), rule)
    assert not result["issues"] and result["unverified"]
    assert result["dimensions"][1]["values"][0]["status"] == "unknown"
    assert sku_check_result(result, "1000008509")["status"] == "unknown"
    assert sku_check_result(plan_sku_rules(product(), None), "1000008509")["status"] == "unknown"


def test_explicit_custom_dimensions_with_no_required_fields_keep_real_sku_data():
    source = {"specGroups": [{"name": "颜色", "values": [
        {"id": "red", "name": "红色款", "url": "https://example.test/red.jpg"},
        {"id": "blue", "name": "蓝色款", "url": ""}]},
        {"name": "尺码", "values": [{"id": "size", "name": "均码", "url": ""}]}],
        "skus": [{"specIds": ["red", "size"], "price": "9.90", "stock": 7, "merchantCode": "原编码"},
                 {"specIds": ["blue", "size"], "price": "12.30", "stock": 4, "merchantCode": ""}]}
    rule = {"productSpecRule": {"skuStandardization": True, "supportPropertyDiy": True,
        "requiredSpecDetails": [{"sellPropertyName": "尺码", "required": False, "supportDiy": True,
                                 "propertyValues": []},
                                {"sellPropertyName": "颜色规格", "required": False, "supportDiy": True,
                                 "propertyValues": []}]}}
    before = deepcopy(source)
    plan = plan_sku_rules(source, rule)
    assert source == before and plan["snapshot"] == before
    assert not plan["issues"] and not plan["unverified"]
    assert plan["dimensions"][0]["platformName"] == "颜色"
    assert plan["dimensions"][0]["allowCustom"] is True
    assert [v["status"] for v in plan["dimensions"][0]["values"]] == ["custom", "custom"]
    check = sku_check_result(plan, "1000003461")
    assert check["status"] == "verified"
    assert ListingSkuCheck.model_validate(check).model_dump() == check


def test_required_size_and_custom_dimensions_keep_combinations_and_validate_standard_values():
    size = {"sellPropertyName": "尺码", "required": True, "supportDiy": False,
            "needPagingQueryValue": False,
            "propertyValues": [{"sellPropertyValueId": "76", "sellPropertyValueName": "均码"}]}
    rule = {"productSpecRule": {"supportPropertyDiy": True, "requiredSpecDetails": [size],
                                 "skuStandardization": True, "maxSpecNumLimit": 3}}
    for name, size_index in [("颜色", 1), ("大小", 0)]:
        groups = [{"name": name, "values": [{"id": "a", "name": "A款"}, {"id": "b", "name": "B款"}]}]
        groups.insert(size_index, {"name": "尺码", "values": [{"id": "u", "name": "均码"}]})
        source = {"specGroups": groups, "skus": [
            {"specIds": [v, "u"] if size_index else ["u", v], "price": "12.00", "stock": 2}
            for v in ["a", "b"]]}
        before = deepcopy(source)
        plan = plan_sku_rules(source, rule)
        assert sku_check_result(plan, "1000009495")["status"] == "verified"
        assert plan["snapshot"] == source == before
        assert plan["standards"] == [{"index": size_index, "valueIndex": 0, "id": "76"}]
        assert [v["status"] for v in plan["dimensions"][1 - size_index]["values"]] == ["custom", "custom"]
        for flag in (False, None):
            strict = deepcopy(rule)
            strict["productSpecRule"]["supportPropertyDiy"] = flag
            assert sku_check_result(plan_sku_rules(source, strict), "1000009495")["status"] != "verified"
        groups[size_index]["values"][0]["name"] = "不匹配"
        assert sku_check_result(plan_sku_rules(source, rule), "1000009495")["status"] != "verified"
        groups.pop(size_index)
        assert any("缺少平台必填规格" in msg for msg in plan_sku_rules(source, rule)["issues"])


def test_empty_optional_field_list_allows_custom_but_missing_rules_do_not():
    source = {"specGroups": [{"name": "商品规格", "values": [{"id": "v", "name": "单件"}]}],
              "skus": [{"specIds": ["v"], "price": "10", "stock": 1}]}
    rule = {"productSpecRule": {"supportPropertyDiy": True, "requiredSpecDetails": []}}
    result = plan_sku_rules(source, rule)
    assert not result["unverified"] and not result["issues"]
    assert sku_check_result(result, "1000001858")["status"] == "verified"
    del rule["productSpecRule"]["requiredSpecDetails"]
    assert plan_sku_rules(source, rule)["unverified"]
    rule["productSpecRule"] = {"supportPropertyDiy": False, "requiredSpecDetails": []}
    assert plan_sku_rules(source, rule)["unverified"]


def test_custom_dimensions_do_not_bypass_required_fields_or_invalid_values():
    source = {"specGroups": [{"name": "款式", "values": [{"id": "v", "name": "单件"}]}],
              "skus": [{"specIds": ["v"], "price": "10", "stock": 1}]}
    rule = {"productSpecRule": {"supportPropertyDiy": True, "requiredSpecDetails": [
        {"sellPropertyName": "尺码大小", "required": True, "supportDiy": False,
         "needPagingQueryValue": False, "propertyValues": [{"sellPropertyValueId": "1", "sellPropertyValueName": "均码"}]}]}}
    assert any("缺少平台必填规格“尺码大小”" in issue for issue in plan_sku_rules(source, rule)["issues"])
    rule["productSpecRule"]["requiredSpecDetails"] = []
    source["specGroups"][0]["values"][0]["name"] = "很" * 51
    assert any("超过平台 50 字" in issue for issue in plan_sku_rules(source, rule)["issues"])
    source["specGroups"][0]["values"] = [{"id": "1", "name": "红|蓝"}, {"id": "2", "name": "红/蓝"}]
    assert any("重复规格值" in issue for issue in plan_sku_rules(source, rule)["issues"])
    source["specGroups"][0]["values"] = [{"id": "1", "name": "红色"}]
    source["specGroups"].append(deepcopy(source["specGroups"][0]))
    assert any("多个规格对应" in issue for issue in plan_sku_rules(source, rule)["issues"])


def test_listing_api_returns_custom_plan_and_does_not_change_product(tmp_path):
    snapshot = {**product(), "version": "a" * 64}
    before = deepcopy(snapshot)
    group = "12345678-1234-1234-1234-123456789012"

    class Service:
        def detail(self, product_id, allowed_groups=None):
            return {"product": {"source_platform": "jushuitan", "group_id": group}}

        def edit_snapshot(self, product_id, allowed_groups=None):
            return deepcopy(snapshot)

    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("trusted", frozenset({"product.update"}))
    app.dependency_overrides[get_service] = Service
    cache = CategoryCache(tmp_path / "category.sqlite3")
    body = {"accountKey": "b" * 64, "shopId": "101", "shopName": "测试店",
            "categoryId": "1000008509", "productId": "manual:12345678", "expectedVersion": "a" * 64,
            "rule": {"productSpecRule": {"supportPropertyDiy": True, "skuStandardization": True,
                                         "requiredSpecDetails": []}}}
    with patch("app.modules.prechecks.sku_rules_api._cache", return_value=cache), TestClient(app) as client:
        response = client.post("/api/v1/sku-rules/plan", json=body)
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "checked" and result["skuCheck"]["status"] == "verified"
    assert result["plan"]["snapshot"] == before and snapshot == before
    assert not result["plan"]["issues"] and not result["plan"]["unverified"]
    assert ListingSkuCheck.model_validate(result["skuCheck"]).model_dump() == result["skuCheck"]


def test_complete_restricted_options_and_required_field_are_enforced():
    rule = apron()
    result = plan_sku_rules(product("不存在的尺寸"), rule)
    assert result["dimensions"][1]["values"][0]["status"] == "invalid"
    assert sku_check_result(result, "1000008509")["status"] == "invalid"
    source = product()
    source["specGroups"] = source["specGroups"][:1]
    assert any("缺少平台必填规格“尺码大小”" in issue for issue in plan_sku_rules(source, rule)["issues"])


def test_duplicate_and_unsafe_platform_ids_are_unverified():
    rule = apron()
    field = rule["productSpecRule"]["requiredSpecDetails"][1]
    field["propertyValues"][1]["sellPropertyValueId"] = 9007199254740992
    assert plan_sku_rules(product(), rule)["dimensions"][1]["values"][0]["status"] == "unknown"
    field["propertyValues"][1]["sellPropertyValueId"] = "38314"
    field["propertyValues"].append(deepcopy(field["propertyValues"][1]))
    assert plan_sku_rules(product(), rule)["dimensions"][1]["values"][0]["status"] == "unknown"


def test_measurements_follow_platform_modules_and_keep_original():
    source = {"specGroups": [{"name": "尺寸大小", "values": [{"id": "s", "name": "10 * 20 * 30 cm"}]}],
              "skus": [{"specIds": ["s"]}]}
    field = {"sellPropertyName": "尺寸大小", "required": False, "supportDiy": True,
             "measureTemplates": [{"templateId": "53", "valueModules": [
                 {"moduleId": "48", "suffix": "*"}, {"moduleId": "49", "suffix": "*"},
                 {"moduleId": "50", "units": [{"unitId": "39", "unitName": "cm"}],
                  "validateRule": {"dataType": "float", "min": 1, "max": 100, "precision": 1}}]}]}
    rule = {"productSpecRule": {"supportPropertyDiy": False, "requiredSpecDetails": [field]}}
    before = deepcopy(source)
    result = plan_sku_rules(source, rule)
    assert source == before
    assert result["snapshot"]["specGroups"][0]["values"][0]["name"] == "10*20*30cm"
    assert result["measures"][0]["info"]["moduleList"][2]["unit"] == {"label": "cm", "value": "39"}
    source["specGroups"][0]["values"][0]["name"] = "10*20*300cm"
    assert plan_sku_rules(source, rule)["unverified"]


def test_unambiguous_generic_group_keeps_images_and_sku_links():
    source = {"specGroups": [{"name": "规格", "values": [{"id": "r", "name": "红色款", "url": "https://example.test/r"},
                                                      {"id": "w", "name": "白色款", "url": ""}]},
                             {"name": "属性", "values": [{"id": "a", "name": "壁挂收纳", "url": ""}]}],
              "skus": [{"specIds": ["r", "a"], "price": "1"}, {"specIds": ["w", "a"], "price": "2"}]}
    rule = {"productSpecRule": {"supportPropertyDiy": False, "requiredSpecDetails": [
        {"sellPropertyName": "颜色分类", "required": False, "supportDiy": True, "supportRemark": True,
         "propertyValues": [{"sellPropertyValueName": "红色"}, {"sellPropertyValueName": "白色"}]}]}}
    before = deepcopy(source)
    result = plan_sku_rules(source, rule)
    assert source == before
    assert not result["issues"] and not result["unverified"]
    assert result["snapshot"]["specGroups"][0]["values"] == before["specGroups"][0]["values"]
    assert [row["specIds"] for row in result["snapshot"]["skus"]] == [["r"], ["w"]]
    assert [note["note"] for note in result["notes"]] == ["壁挂收纳", "壁挂收纳"]


def test_api_checks_current_saved_product_and_caches_only_rule_data(tmp_path):
    snapshot = {**product(), "version": "a" * 64}
    before = deepcopy(snapshot)
    group = "12345678-1234-1234-1234-123456789012"

    class Service:
        def detail(self, product_id, allowed_groups=None):
            assert product_id == "manual:12345678"
            assert allowed_groups is None
            return {"product": {"source_platform": "jushuitan", "group_id": group}}

        def edit_snapshot(self, product_id, allowed_groups=None):
            return deepcopy(snapshot)

    principal = Principal("trusted", frozenset({"product.update", "category.read", "category.rules_write"}))
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: principal
    app.dependency_overrides[get_service] = Service
    cache = CategoryCache(tmp_path / "category.sqlite3")
    body = {"accountKey": "b" * 64, "shopId": "101", "shopName": "测试店",
            "categoryId": "1000008509", "productId": "manual:12345678", "expectedVersion": "a" * 64}
    with patch("app.modules.prechecks.sku_rules_api._cache", return_value=cache), TestClient(app) as client:
        miss = client.post("/api/v1/sku-rules/plan", json=body)
        assert miss.status_code == 200 and miss.json() == {"status": "rule_missing", "generation": 0}
        source = apron()
        source["productSpecRule"]["token"] = "never persisted"
        source["productSpecRule"]["requiredSpecDetails"][0]["cookie"] = "never persisted"
        checked = client.post("/api/v1/sku-rules/plan", json={**body, "generation": 0, "rule": source})
        assert checked.status_code == 200
        assert checked.json()["cached"] is True and checked.json()["skuCheck"]["status"] == "verified"
        assert snapshot == before
        again = client.post("/api/v1/sku-rules/plan", json=body)
        assert again.json()["skuCheck"] == checked.json()["skuCheck"]
        read = client.post("/api/v1/sku-rules/read", json={key: body[key] for key in ("accountKey", "shopId", "categoryId")})
        assert read.status_code == 200 and read.json()["status"] == "available"
        assert "never persisted" not in json.dumps(read.json(), ensure_ascii=False)
        assert read.json()["rule"]["productSpecRule"]["requiredSpecDetails"][1]["propertyValues"][1]["sellPropertyValueId"] == "38314"
        category_form = client.post("/api/v1/sku-rules/category", json={"categoryId": "1000008509"})
        assert category_form.status_code == 200 and category_form.json()["status"] == "available"
        assert category_form.json()["shops"] == [{"id": "101", "name": "测试店"}]
        assert "accountKey" not in json.dumps(category_form.json())
        second = deepcopy(cache.sku_rules("1000008509")[0])
        second["shopId"], second["shopName"] = "102", "另一店"
        second["rule"]["productSpecRule"]["requiredSpecDetails"][1]["supportDiy"] = True
        assert cache.put_sku_rule("b" * 64 + ":102", "1000008509", second, 0)
        conflict = client.post("/api/v1/sku-rules/category", json={"categoryId": "1000008509"}).json()
        assert conflict["status"] == "inconsistent" and "rule" not in conflict
        assert client.post("/api/v1/sku-rules/plan", json={**body, "expectedVersion": "c" * 64}).status_code == 409
        assert client.post("/api/v1/sku-rules/plan", json={**body, "categoryId": "1000005114"}).status_code == 409
        assert snapshot == before


def test_token_without_rule_write_cannot_modify_shared_cache(tmp_path):
    snapshot = {**product(), "version": "a" * 64}
    group = "12345678-1234-1234-1234-123456789012"

    class Service:
        def detail(self, product_id, allowed_groups=None):
            assert allowed_groups == frozenset({group})
            return {"product": {"source_platform": "jushuitan", "group_id": group}}

        def edit_snapshot(self, product_id, allowed_groups=None):
            return deepcopy(snapshot)

    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal(
        "scoped", frozenset({"product.update"}), frozenset({group}))
    app.dependency_overrides[get_service] = Service
    cache = CategoryCache(tmp_path / "category.sqlite3")
    body = {"accountKey": "b" * 64, "shopId": "101", "shopName": "测试店", "categoryId": "1000008509",
            "productId": "manual:12345678", "expectedVersion": "a" * 64, "generation": 0, "rule": apron()}
    with patch("app.modules.prechecks.sku_rules_api._cache", return_value=cache), TestClient(app) as client:
        response = client.post("/api/v1/sku-rules/plan", json=body)
        assert response.status_code == 200 and response.json()["skuCheck"]["status"] == "verified"
        assert response.json()["cached"] is False
        assert cache.sku_rules("1000008509") == []
        assert client.post("/api/v1/sku-rules/read", json={key: body[key] for key in ("accountKey", "shopId", "categoryId")}).status_code == 403
        app.dependency_overrides[require_api_access] = lambda: Principal(
            "scoped-trusted", frozenset({"product.update", "category.rules_write"}), frozenset({group}))
        response = client.post("/api/v1/sku-rules/plan", json=body)
        assert response.status_code == 200 and response.json()["cached"] is True
        assert len(cache.sku_rules("1000008509")) == 1


def test_late_rule_fetch_cannot_overwrite_a_newer_rule(tmp_path):
    cache = CategoryCache(tmp_path / "category.sqlite3")
    scope, category = "a" * 64 + ":101", "1000008509"
    assert cache.sku_rule_generation(scope, category) == 0
    first = {"formatVersion": 1, "shopName": "店 A", "fetchedAt": 1000, "rule": apron()}
    second = {**deepcopy(first), "shopName": "不应覆盖"}
    assert cache.put_sku_rule(scope, category, first, 0) is True
    assert cache.put_sku_rule(scope, category, second, 0) is False
    assert cache.get("sku_rule_v1", scope, category)["shopName"] == "店 A"
    assert cached_category_rule(cache, category, now=1001)["shopName"] == "店 A"
    other = {**deepcopy(first), "shopName": "店 B"}
    other["rule"]["productSpecRule"]["requiredSpecDetails"][1]["supportDiy"] = True
    assert cache.put_sku_rule("a" * 64 + ":102", category, other, 0) is True
    assert cached_category_rule(cache, category, now=1001) is None
    assert cached_category_rule(cache, category, now=1000 + 24 * 60 * 60) is None


def test_auto_precheck_does_not_change_category_and_stops_routing_if_rules_missing(tmp_path):
    import time

    snapshot = {**product(), "version": "a" * 64}
    before = deepcopy(snapshot)
    detail = {"product": {"source_platform": "jushuitan", "title": "测试商品",
                          "main_image_url": "https://example.test/image"},
              "images": [], "skus": [{"current_price": "12"}], "sourceCategoryId": None,
              "targetCategory": [{"id": "1000008509", "name": "围裙"}],
              "sourceAttributes": [], "targetAttributes": []}

    class Repository:
        def detail(self, product_id):
            return deepcopy(detail)

        def edit_snapshot(self, product_id):
            return deepcopy(snapshot)

    path = tmp_path / "category.sqlite3"
    service = SimpleNamespace(repository=Repository(), settings=SimpleNamespace(
        sku_rule_precheck_enabled=True, category_cache_file=path))
    with patch("app.modules.prechecks.service.schema_auto", return_value=SimpleNamespace(attributes=[], shopId="shop1")):
        missing = check_product("manual:12345678", service, None, None)
        assert missing["status"] == "failed"
        assert missing["skuCheck"]["status"] == "unknown"
        cache = CategoryCache(path)
        scope = "b" * 64 + ":101"
        rule = {"formatVersion": 1, "shopName": "测试店", "fetchedAt": int(time.time()), "rule": apron()}
        assert cache.put_sku_rule(scope, "1000008509", rule, 0)
        # An unrelated listing-tool cache cannot establish Douyin precheck rules.
        assert check_product("manual:12345678", service, None, None)["status"] == "failed"
        direct = {"items": [
            {"required": True, "additions": {"cp_id": 2752, "name": "颜色分类", "support_diy": True,
                "ui_type": "cascader_multi_select", "property_values": []}},
            {"required": True, "additions": {"cp_id": 4704, "name": "尺码大小",
                "ui_type": "cascader_multi_select", "property_values": [
                    {"cp_id": 4704, "cpv_id": 38314, "value": "均码", "is_leaf": True}]}}], "additions": {}}
        cache.reserve_douyin_sku("1000008509", "manual:12345678", 1)
        assert cache.put_douyin_sku("other-shop", "1000008509", "manual:12345678", 1, direct)
        # A different shop's cache is never used as proof for this check.
        assert check_product("manual:12345678", service, None, None)["status"] == "failed"
        assert cache.put_douyin_sku("shop1", "1000008509", "manual:12345678", 1, direct)
        verified = check_product("manual:12345678", service, None, None)
        assert verified["status"] == "ready" and verified["skuCheck"]["status"] == "verified"
        snapshot["specGroups"][1]["values"][0]["name"] = "不支持的尺码"
        blocked = check_product("manual:12345678", service, None, None)
        assert blocked["status"] == "needs_completion"
        assert any(issue["code"] == "sku_platform_rule" for issue in blocked["issueDetails"])
    assert snapshot["category"] == before["category"]
    assert detail["targetCategory"] == before["category"]
