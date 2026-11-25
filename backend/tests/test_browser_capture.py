import pytest
from pydantic import ValidationError

from app.modules.products.browser_capture import BrowserCapture, browser_source_images, build_browser_uu


def sample():
    return {
        "productId": "3839700432112975915",
        "groupId": "856d9127-c965-4ed2-bab0-187dc2de3c21",
        "title": "测试商品",
        "mainImages": ["https://fixture.invalid/main.jpg"],
        "detailImages": ["https://fixture.invalid/detail.jpg"],
        "skus": [
            {"skuId": "3688380707366146", "image": "https://fixture.invalid/sku-a.jpg", "specs": [
                {"name": "颜色", "value": "红色", "valueId": "101", "image": "https://fixture.invalid/sku-a.jpg"},
                {"name": "尺码", "value": "大号", "valueId": "201", "image": None},
            ]},
            {"skuId": "3688380707366147", "image": None, "specs": [
                {"name": "颜色", "value": "蓝色", "valueId": "102", "image": None},
                {"name": "尺码", "value": "大号", "valueId": "201", "image": None},
            ]},
        ],
    }


def test_builds_partial_uu_with_original_ids_without_inventing_prices_or_sku_images():
    body = BrowserCapture.model_validate(sample())
    package, skus, images, warnings = build_browser_uu(body)
    assert package["goodsId"] == "3839700432112975915"
    assert package["goodsInfo"]["goodsImageList"] == ["https://fixture.invalid/main.jpg"]
    assert package["goodsDetailInfo"]["detail_imgs"][0]["url_list"] == ["https://fixture.invalid/detail.jpg"]
    assert package["goodsInfo"]["skuInfoMap"]["101_201"]["sku_id"] == "3688380707366146"
    assert package["goodsInfo"]["skuInfoMap"]["102_201"]["sku_id"] == "3688380707366147"
    values = package["spec_detail_value"]["value"][0]["spec_values"]
    assert values[0]["img_url"] == "https://fixture.invalid/sku-a.jpg"
    assert values[1]["img_url"] == ""
    for row in package["goodsSkuInfo"]["spec_detail"]["value"]:
        assert row["price"] == "" and row["stock_info"]["stock_num"] is None and row["sku_status"] is None
    assert skus[0] == {"skuId": "3688380707366146", "name": "颜色: 红色 / 尺码: 大号"}
    assert [image["type"] for image in images] == ["main", "detail", "sku"]
    assert "部分 SKU 图片未取得" in warnings


def test_unknown_sku_image_association_is_not_misrepresented_as_a_spec_picture():
    raw = sample()
    raw["skus"][0]["specs"][0]["image"] = None
    package, _, images, warnings = build_browser_uu(BrowserCapture.model_validate(raw))
    assert package["goodsInfo"]["skuInfoMap"]["101_201"]["_browser_sku_image"] == "https://fixture.invalid/sku-a.jpg"
    assert package["spec_detail_value"]["value"][0]["spec_values"][0]["img_url"] == ""
    assert any(item["type"] == "sku" and item["url"] == "https://fixture.invalid/sku-a.jpg" for item in images)
    assert "部分 SKU 图片无法可靠对应到规格值" in warnings


def test_shared_spec_value_does_not_backfill_a_different_sku_with_missing_image():
    raw = sample()
    raw["skus"][1]["specs"][0] = {"name": "颜色", "value": "红色", "valueId": "101", "image": None}
    raw["skus"][1]["specs"][1] = {"name": "尺码", "value": "小号", "valueId": "202", "image": None}
    package, _, _, warnings = build_browser_uu(BrowserCapture.model_validate(raw))
    assert package["spec_detail_value"]["value"][0]["spec_values"][0]["img_url"] == ""
    assert package["goodsInfo"]["skuInfoMap"]["101_201"]["_browser_sku_image"] == "https://fixture.invalid/sku-a.jpg"
    assert "_browser_sku_image" not in package["goodsInfo"]["skuInfoMap"]["101_202"]
    assert "部分规格图片缺失，未替其他 SKU 填补" in warnings


def test_source_sku_images_require_an_explicit_unambiguous_sku_id():
    sku_map = {
        "11": {"sku_id": "101", "_browser_sku_image": "https://fixture.invalid/one.jpg"},
        "12": {"sku_id": "102"},
        "13": {"sku_id": "103", "_browser_sku_image": "https://fixture.invalid/a.jpg"},
        "14": {"sku_id": "103", "_browser_sku_image": "https://fixture.invalid/b.jpg"},
        "15": {"sku_id": "104", "_browser_sku_image": "http://fixture.invalid/insecure.jpg"},
        "16": {"_browser_sku_image": "https://fixture.invalid/no-id.jpg"},
    }
    assert browser_source_images(sku_map) == {"101": "https://fixture.invalid/one.jpg"}


@pytest.mark.parametrize("change", [
    lambda value: value["skus"].append(value["skus"][0]),
    lambda value: value["skus"][0]["specs"][0].update(valueId="1_2"),
    lambda value: value["skus"][0]["specs"][0].update(value=None),
    lambda value: value["skus"][0]["specs"][0].update(value="  "),
    lambda value: value["skus"][1]["specs"][1].update(value="中号"),
    lambda value: value["skus"][1]["specs"][1].update(valueId="101"),
    lambda value: value["mainImages"].append("https://name:password@fixture.invalid/a"),
    lambda value: value.update(cookie="not-allowed"),
    lambda value: value.update(productId=3839700432112975915),
])
def test_rejects_ambiguous_or_unsafe_inputs(change):
    raw = sample()
    change(raw)
    with pytest.raises(ValidationError):
        BrowserCapture.model_validate(raw)


def test_import_requires_create_and_group_permission_and_respects_token_scope(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.service import ProductService

    class Repository:
        calls = []

        def create_browser_capture(self, capture, package, skus, images, warnings, allowed_groups=None):
            self.calls.append((capture, package, skus, images, allowed_groups))
            return {"status": "created", "productId": capture.productId, "warnings": warnings}

    monkeypatch.setenv("BACKEND_API_TOKEN", "isolated-admin")
    monkeypatch.setenv("BACKEND_SCOPED_TOKEN_STORE_FILE", str(tmp_path / "tokens.sqlite3"))
    monkeypatch.setenv("BACKEND_ENABLE_PRODUCT_WRITES", "true")
    monkeypatch.delenv("BACKEND_API_TOKEN_FILE", raising=False)
    get_settings.cache_clear()
    repository = Repository()
    app = create_application()
    app.dependency_overrides[get_service] = lambda: ProductService(repository, get_settings())
    admin = {"Authorization": "Bearer isolated-admin"}
    body = sample()
    with TestClient(app) as client:
        def token(permissions, groups):
            response = client.post("/api/v1/tokens", headers=admin,
                                   json={"name": "test", "permissions": permissions, "groupIds": groups})
            assert response.status_code == 201
            return {"Authorization": "Bearer " + response.json()["token"]}
        missing = token(["product.create", "group.read"], [body["groupId"]])
        assert client.get("/api/v1/capabilities", headers=missing).json()["browserCapture"] is False
        assert client.post("/api/v1/products/browser-captures", headers=missing, json=body).status_code == 403
        scoped = token(["product.read", "product.create", "group.read", "group.assign"], [body["groupId"]])
        assert client.get("/api/v1/capabilities", headers=scoped).json()["browserCapture"] is True
        wrong_group = {**body, "groupId": "7b205b69-8e1e-4f53-9ab2-cb495f3c906c"}
        assert client.post("/api/v1/products/browser-captures", headers=scoped, json=wrong_group).status_code == 403
        result = client.post("/api/v1/products/browser-captures", headers=scoped, json=body)
        assert result.status_code == 200 and result.json()["status"] == "created"
        assert len(repository.calls) == 1
        assert repository.calls[0][1]["goodsId"] == body["productId"]
        assert repository.calls[0][4] == frozenset({body["groupId"]})
    get_settings.cache_clear()
