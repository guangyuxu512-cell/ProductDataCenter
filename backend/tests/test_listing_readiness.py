from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.security.access import require_api_access
from app.core.security.scoped_tokens import Principal
from app.main import create_application
from app.modules.prechecks.listing_readiness import ListingReadinessStore, ListingReport


GROUP = "12345678-1234-1234-1234-123456789012"
OTHER = "12345678-1234-1234-1234-123456789013"
PRODUCT = "manual:12345678"
VERSION = "a" * 64


def report(**changes):
    value = {"productId": PRODUCT, "version": VERSION, "groupId": GROUP,
             "shopId": "101", "shopName": "测试店", "stage": "check", "status": "blocked",
             "observedAt": datetime.now(timezone.utc).isoformat(), "issues": [
                 {"kind": "product", "code": "missing_attribute", "message": "缺少材质",
                  "tab": "attributes", "fieldId": "123"}]}
    value.update(changes)
    return value


def test_store_separates_shops_and_actual_listing_from_checks(tmp_path):
    store = ListingReadinessStore(tmp_path / "listing.sqlite3")
    now = datetime.now(timezone.utc)
    old = ListingReport(**report(observedAt=(now - timedelta(minutes=2)).isoformat()))
    new = ListingReport(**report(observedAt=now.isoformat(), issues=[
        {"kind": "product", "code": "missing_attribute", "message": "缺少产地"}]))
    other_shop = ListingReport(**report(shopId="102", shopName="另一店"))
    result = ListingReport(**report(stage="publish", status="failed", issues=[
        {"kind": "shop", "code": "size_template", "message": "店铺没有尺码模板"}]))
    assert store.save([new, other_shop, result]) == 3
    assert store.save([old]) == 0
    rows = store.read([PRODUCT])
    assert len(rows) == 3
    assert any(item["shopId"] == "101" and item["stage"] == "check" and
               item["issues"][0]["message"] == "缺少产地" for item in rows)
    assert any(item["stage"] == "publish" and item["issues"][0]["kind"] == "shop" for item in rows)


def test_results_do_not_claim_success_with_issues_and_secrets_are_removed():
    with pytest.raises(ValidationError):
        ListingReport(**report(status="ready"))
    value = ListingReport(**report(issues=[{"kind": "platform", "code": "platform_error",
        "message": "失败 https://example.test/?token=abc Bearer secret pdc_123_secret"}]))
    assert "secret" not in value.issues[0].message
    assert "token=" not in value.issues[0].message


def test_check_cache_is_shared_and_fenced_by_product_version(tmp_path):
    store = ListingReadinessStore(tmp_path / "listing.sqlite3")
    principal = Principal("one", frozenset({"product.read", "product.update"}), frozenset({GROUP}))
    current = {PRODUCT: {"version": VERSION, "groupId": GROUP}}
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: principal
    cache = {"schemaVersion": 1, "adapterVersion": "1", "accountKey": "b" * 64, "title": "测试商品",
             "category": [{"id": "11", "name": "家居"}],
             "supplierAttributes": [{"id": "0", "name": "品牌", "values": ["无品牌"]}],
             "sizeTemplate": None, "warnings": []}
    with patch("app.modules.prechecks.listing_readiness_api._store", side_effect=lambda: ListingReadinessStore(store.path)), \
         patch("app.modules.prechecks.listing_readiness_api._versions", side_effect=lambda ids, groups:
               {key: current[key] for key in ids if key in current and current[key]["groupId"] in groups}), \
         TestClient(app) as client:
        assert client.post("/api/v1/listing-readiness/reports", json={"reports": [
            report(status="ready", issues=[], checkCache=cache)]}).json()["saved"] == 1
        row = client.post("/api/v1/listing-readiness/query", json={"productIds": [PRODUCT]}).json()["reports"][0]
        assert row["stale"] is False and row["checkCache"] == cache
        current[PRODUCT] = {"version": "c" * 64, "groupId": GROUP}
        row = client.post("/api/v1/listing-readiness/query", json={"productIds": [PRODUCT]}).json()["reports"][0]
        assert row["stale"] is True


def test_check_cache_rejects_credentials_unknown_fields_and_publish_records():
    cache = {"schemaVersion": 1, "adapterVersion": "1", "accountKey": "b" * 64,
             "category": [{"id": "11", "name": "家居"}]}
    with pytest.raises(ValidationError):
        ListingReport(**report(status="ready", issues=[], checkCache={**cache, "cookie": "secret"}))
    with pytest.raises(ValidationError):
        ListingReport(**report(status="ready", issues=[], checkCache={**cache,
            "supplierAttributes": [{"id": "1", "name": "材质", "values": ["Bearer secret"]}]}))
    with pytest.raises(ValidationError):
        ListingReport(**report(stage="publish", status="success", issues=[], checkCache=cache))


def test_sku_check_reports_preserve_real_rule_values_and_shop_boundaries(tmp_path):
    # Abridged from HuanYu's live 2026-11-29 Jushuitan rule for apron category 1000008509.
    sku = {"schemaVersion": 1, "categoryId": "1000008509", "status": "verified", "dimensions": [
        {"sourceName": "颜色分类", "platformName": "颜色分类", "platformId": "2752", "required": True,
         "allowCustom": True, "values": [{"name": "自定义颜色", "status": "custom", "optionId": None}]},
        {"sourceName": "尺码大小", "platformName": "尺码大小", "platformId": "4704", "required": True,
         "allowCustom": False, "values": [{"name": "均码", "status": "standard", "optionId": "38314"}]},
    ]}
    store = ListingReadinessStore(tmp_path / "listing.sqlite3")
    principal = Principal("writer", frozenset({"product.read", "product.update"}), frozenset({GROUP}))
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: principal
    current = {PRODUCT: {"version": VERSION, "groupId": GROUP}}
    blocked = report(shopId="102", shopName="另一店", issues=[{"kind": "compatibility", "code": "sku_platform_rule",
                     "message": "尺码不在平台选项中", "tab": "sku"}], skuCheck={**sku, "status": "invalid"})
    with patch("app.modules.prechecks.listing_readiness_api._store", return_value=store), \
         patch("app.modules.prechecks.listing_readiness_api._versions", return_value=current), TestClient(app) as client:
        result = client.post("/api/v1/listing-readiness/reports", json={"reports": [
            report(status="ready", issues=[], skuCheck=sku), blocked]})
        assert result.status_code == 200 and result.json()["saved"] == 2
        rows = client.post("/api/v1/listing-readiness/query", json={"productIds": [PRODUCT]}).json()["reports"]
        by_shop = {row["shopId"]: row for row in rows}
        assert by_shop["101"]["skuCheck"] == sku
        assert by_shop["102"]["skuCheck"]["status"] == "invalid"
        assert by_shop["102"]["issues"][0]["code"] == "sku_platform_rule"
        current[PRODUCT] = {"version": "c" * 64, "groupId": GROUP}
        assert all(row["stale"] for row in client.post("/api/v1/listing-readiness/query",
                   json={"productIds": [PRODUCT]}).json()["reports"])


def test_sku_rule_evidence_cannot_claim_unknown_as_verified_or_include_credentials():
    sku = {"schemaVersion": 1, "categoryId": "1000008509", "status": "verified", "dimensions": [
        {"sourceName": "尺码", "platformName": "尺码大小", "platformId": "4704", "required": True,
         "allowCustom": False, "values": [{"name": "未知", "status": "unknown", "optionId": None}]},
    ]}
    with pytest.raises(ValidationError):
        ListingReport(**report(status="ready", issues=[], skuCheck=sku))
    sku["status"] = "unknown"
    with pytest.raises(ValidationError):
        ListingReport(**report(status="ready", issues=[], skuCheck=sku))
    with pytest.raises(ValidationError):
        ListingReport(**report(status="unknown", issues=[], skuCheck={**sku, "cookie": "secret"}))
    sku["dimensions"][0]["values"][0]["name"] = "Bearer secret"
    with pytest.raises(ValidationError):
        ListingReport(**report(status="unknown", issues=[], skuCheck=sku))


def test_query_distinguishes_group_move_from_changed_product_and_clock(tmp_path):
    store = ListingReadinessStore(tmp_path / "listing.sqlite3")
    store.save([ListingReport(**report(status="ready", issues=[]))])
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("reader", frozenset({"product.read"}))
    current = {PRODUCT: {"version": VERSION, "groupId": GROUP}}
    with patch("app.modules.prechecks.listing_readiness_api._store", return_value=store), \
         patch("app.modules.prechecks.listing_readiness_api._versions", return_value=current), TestClient(app) as client:
        def read():
            return client.post("/api/v1/listing-readiness/query", json={"productIds": [PRODUCT]}).json()["reports"][0]
        same = read()
        assert same["stale"] is False and same["productVersionCurrent"] is True
        current[PRODUCT] = {"version": VERSION, "groupId": OTHER}
        moved = read()
        assert moved["stale"] is True and moved["productVersionCurrent"] is True
        current[PRODUCT] = {"version": "b" * 64, "groupId": OTHER}
        changed = read()
        assert changed["stale"] is True and changed["productVersionCurrent"] is False


def test_api_fences_changed_product_and_scopes_reads(tmp_path):
    store = ListingReadinessStore(tmp_path / "listing.sqlite3")
    principal = Principal("one", frozenset({"product.read", "product.update"}), frozenset({GROUP}))
    current = {PRODUCT: {"version": VERSION, "groupId": GROUP}}
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: principal
    with patch("app.modules.prechecks.listing_readiness_api._store", return_value=store), \
         patch("app.modules.prechecks.listing_readiness_api._versions", side_effect=lambda ids, groups:
               {key: current[key] for key in ids if key in current and current[key]["groupId"] in groups}) as versions, \
         TestClient(app) as client:
        response = client.post("/api/v1/listing-readiness/reports", json={"reports": [report()]})
        assert response.status_code == 200
        assert response.json()["saved"] == 1
        assert versions.call_args.args[1] == frozenset({GROUP})
        rows = client.post("/api/v1/listing-readiness/query", json={"productIds": [PRODUCT]}).json()["reports"]
        assert len(rows) == 1 and rows[0]["stale"] is False
        current[PRODUCT] = {"version": "b" * 64, "groupId": GROUP}
        assert client.post("/api/v1/listing-readiness/reports", json={"reports": [report()]}).json()["stale"] == [PRODUCT]
        rows = client.post("/api/v1/listing-readiness/query", json={"productIds": [PRODUCT]}).json()["reports"]
        assert rows[0]["stale"] is True
        current[PRODUCT] = {"version": VERSION, "groupId": OTHER}
        assert client.post("/api/v1/listing-readiness/query", json={"productIds": [PRODUCT]}).json()["reports"] == []
        assert client.post("/api/v1/listing-readiness/reports", json={"reports": [report()]}).json()["unavailable"] == [PRODUCT]


def test_api_requires_write_permission_to_report(tmp_path):
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("read", frozenset({"product.read"}))
    with TestClient(app) as client:
        assert client.post("/api/v1/listing-readiness/reports", json={"reports": [report()]}).status_code == 403


def test_future_device_clock_is_recorded_as_uncertain_instead_of_blocking_the_queue(tmp_path):
    store = ListingReadinessStore(tmp_path / "listing.sqlite3")
    principal = Principal("one", frozenset({"product.read", "product.update"}), frozenset({GROUP}))
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: principal
    current = {PRODUCT: {"version": VERSION, "groupId": GROUP}}
    with patch("app.modules.prechecks.listing_readiness_api._store", return_value=store), \
         patch("app.modules.prechecks.listing_readiness_api._versions", return_value=current), TestClient(app) as client:
        future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        response = client.post("/api/v1/listing-readiness/reports", json={"reports": [report(observedAt=future)]})
        assert response.status_code == 200 and response.json()["clockAdjusted"] == [PRODUCT]
        result = client.post("/api/v1/listing-readiness/query", json={"productIds": [PRODUCT]}).json()["reports"][0]
        assert result["clockAdjusted"] is True and result["stale"] is True
        assert result["productVersionCurrent"] is False
