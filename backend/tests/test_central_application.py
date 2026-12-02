from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import create_application
from app.modules.central.api import get_central_client
from app.modules.central.client import CentralApplicationClient, CentralConnectionError


APPLICATION_TOKEN = "synthetic-application-token-0123456789abcdef"
PRODUCT_TOKEN = "synthetic-product-token-0123456789abcdef"
RPA_TOKEN = "synthetic-rpa-token"
COOKIE_VALUE = "synthetic-store-cookie-never-expose"


@pytest.fixture
def configured(tmp_path):
    token_path = tmp_path / "central_token"
    token_path.write_text(APPLICATION_TOKEN + "\n")
    return Settings(
        _env_file=None, central_application_enabled=True,
        central_application_base_url="https://central.test",
        central_application_token_file=token_path,
        api_token=PRODUCT_TOKEN, rpa_api_token=RPA_TOKEN,
    )


def shop(shop_id, platform="douyin", status="valid"):
    return {"shop_id": str(shop_id), "display_name": "测试店铺", "platform": platform, "session_status": status}




def mock_client(settings, handler):
    return CentralApplicationClient(settings, transport=httpx.MockTransport(handler))


def test_shop_inventory_only_comes_from_authorized_worker_mappings(configured):
    shop_id = uuid4()
    def handler(request):
        assert request.url.path == "/internal/applications/v1/worker-prechecks/shops"
        assert request.headers["X-Application-ID"] == "product-library"
        assert request.headers["Authorization"] == "Bearer " + APPLICATION_TOKEN
        return httpx.Response(200, json=[shop(shop_id)])
    client = mock_client(configured, handler)
    assert client.list_shops()[0].shop_id == shop_id
    assert not hasattr(client, "read_session")


def test_device_shop_directory_preserves_device_identity(configured):
    device, shop_id = uuid4(), uuid4()
    def handler(request):
        assert request.url.path == "/internal/applications/v1/worker-prechecks/device-shops"
        assert request.headers["Authorization"] == "Bearer " + APPLICATION_TOKEN
        return httpx.Response(200, headers={"Cache-Control": "no-store"}, json=[{
            "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123",
            "shop_id": str(shop_id), "display_name": "测试店铺", "platform": "douyin",
            "session_status": "valid", "session_revision": "a" * 64,
            "worker_version": "0.5.26", "capability_version": "2.0.3"}])
    mapping = mock_client(configured, handler).list_device_shops()[0]
    assert mapping.device_id == device and mapping.shop_id == shop_id
    assert not hasattr(mapping, "cookies")


def test_native_executor_directory_is_versioned_strict_and_no_store(configured):
    device, shop_id, instance = uuid4(), uuid4(), uuid4()
    entry = {"device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123",
             "shop_id": str(shop_id), "display_name": "测试店铺", "platform": "douyin",
             "session_status": "captured", "session_revision": "a" * 64,
             "executor_kind": "workstation", "executor_version": "0.6.0-dev.109",
             "capability_version": "2.0.3", "instance_id": str(instance), "generation": 1}
    def response(body, cache="no-store"):
        def handler(request):
            assert request.url.path == "/internal/applications/v1/workstations/precheck-device-shops"
            assert dict(request.url.params) == {"device_id": str(device), "executor_kind": "workstation"}
            assert request.headers["Authorization"] == "Bearer " + APPLICATION_TOKEN
            return httpx.Response(200, headers={"Cache-Control": cache}, json=body)
        return mock_client(configured, handler)
    row = response([entry]).list_precheck_executor_shops(device, "workstation")[0]
    assert row.device_id == device and row.instance_id == instance and row.generation == 1
    legacy = {**entry, "executor_kind": "worker", "instance_id": None, "generation": None}
    assert response([legacy]).list_precheck_executor_shops(device, "workstation")[0].executor_kind == "worker"
    for invalid in ({**entry, "generation": True}, {**entry, "instance_id": None},
                    {**legacy, "generation": 1}, {**entry, "cookie": "must-not-be-accepted"}):
        with pytest.raises(CentralConnectionError, match="invalid_response"):
            response([invalid]).list_precheck_executor_shops(device, "workstation")
    with pytest.raises(CentralConnectionError, match="invalid_response"):
        response([entry], cache="private").list_precheck_executor_shops(device, "workstation")


def test_native_executor_directory_accepts_five_hundred_full_unicode_shop_rows(configured):
    import json
    device, shop_id, instance = uuid4(), uuid4(), uuid4()
    entry = {"device_id": str(device), "local_shop_id": "店" * 160, "platform_shop_id": "货" * 160,
             "shop_id": str(shop_id), "display_name": "🛍" * 200, "platform": "douyin",
             "session_status": "captured", "session_revision": "a" * 64,
             "executor_kind": "workstation", "executor_version": "0.6.0-dev.109",
             "capability_version": "2.0.3", "instance_id": str(instance), "generation": 1}
    body = json.dumps([entry] * 500, ensure_ascii=False).encode("utf-8")
    assert 1024 * 1024 < len(body) < 2 * 1024 * 1024
    client = mock_client(configured, lambda _: httpx.Response(200, headers={"Cache-Control": "no-store"}, content=body))
    assert len(client.list_precheck_executor_shops(device, "workstation")) == 500


def test_native_only_shop_list_never_uses_worker_directory(configured):
    device, shop_id, instance = uuid4(), uuid4(), uuid4()
    native = {"device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123",
              "shop_id": str(shop_id), "display_name": "测试店铺", "platform": "douyin",
              "session_status": "captured", "session_revision": "a" * 64,
              "executor_kind": "workstation", "executor_version": "0.6.0-dev.109",
              "capability_version": "2.0.3", "instance_id": str(instance), "generation": 1}
    settings = configured.model_copy(update={"worker_precheck_enabled": False,
        "native_workstation_precheck_enabled": True, "direct_workstation_precheck_devices": str(device)})
    calls = []
    def handler(request):
        calls.append(request.url.path)
        assert request.url.path == "/internal/applications/v1/workstations/precheck-device-shops"
        return httpx.Response(200, headers={"Cache-Control": "no-store"}, json=[native])
    shops = mock_client(settings, handler).list_shops()
    assert len(shops) == 1 and shops[0].shop_id == shop_id
    assert calls == ["/internal/applications/v1/workstations/precheck-device-shops"]


def test_mixed_shop_list_excludes_worker_rows_for_switched_devices(configured):
    migrated, other, instance = uuid4(), uuid4(), uuid4()
    old_shop, new_shop, other_shop = uuid4(), uuid4(), uuid4()
    base = {"local_shop_id": "local", "platform_shop_id": "123", "display_name": "测试店铺",
            "platform": "douyin", "session_status": "captured", "session_revision": "a" * 64,
            "capability_version": "2.0.3"}
    legacy = [{**base, "device_id": str(device), "shop_id": str(shop_id), "worker_version": "0.5.27"}
              for device, shop_id in ((migrated, old_shop), (other, other_shop))]
    native = {**base, "device_id": str(migrated), "shop_id": str(new_shop), "executor_kind": "workstation",
              "executor_version": "0.6.0-dev.109", "instance_id": str(instance), "generation": 1}
    settings = configured.model_copy(update={"worker_precheck_enabled": True,
        "native_workstation_precheck_enabled": True, "direct_workstation_precheck_devices": str(migrated)})
    def handler(request):
        rows = legacy if request.url.path.endswith('/worker-prechecks/device-shops') else [native]
        return httpx.Response(200, headers={"Cache-Control": "no-store"}, json=rows)
    assert {row.shop_id for row in mock_client(settings, handler).list_shops()} == {new_shop, other_shop}


def test_direct_worker_authentication_checks_device_without_task_data(configured):
    device = uuid4()
    worker_token = "ccw_" + "x" * 64
    def handler(request):
        assert request.url.path == "/api/v1/worker/provisioning"
        assert request.headers["Authorization"] == "Bearer " + worker_token
        assert "X-Application-ID" not in request.headers
        assert not request.content
        return httpx.Response(200, headers={"Cache-Control": "no-store"},
                              json={"device_id": str(device), "device_display_name": "fixture", "device_enabled": True})
    client = mock_client(configured, handler)
    client.authenticate_worker(device, worker_token)
    with pytest.raises(CentralConnectionError, match="worker_denied"):
        client.authenticate_worker(uuid4(), worker_token)


def test_native_executor_authenticates_without_worker_provisioning(configured):
    device = uuid4()
    token = "ccw_" + "x" * 64
    def handler(request):
        assert request.url.path == "/api/v1/workstations/identity"
        assert request.headers["Authorization"] == "Bearer " + token
        assert request.headers["X-Device-ID"] == str(device)
        assert not request.content
        return httpx.Response(200, headers={"Cache-Control": "no-store"},
                              json={"device_id": str(device), "device_enabled": True})
    client = mock_client(configured, handler)
    client.authenticate_workstation(device, token)
    for status in (401, 403, 404):
        denied = mock_client(configured, lambda _: httpx.Response(status))
        with pytest.raises(CentralConnectionError, match="worker_denied"):
            denied.authenticate_workstation(device, token)


def test_legacy_precheck_status_is_strict_and_noncaching(configured):
    def handler(request):
        assert request.url.path == "/internal/applications/v1/worker-prechecks/inflight"
        return httpx.Response(200, headers={"Cache-Control": "no-store"}, json={"count": 3})
    assert mock_client(configured, handler).legacy_prechecks_inflight() == 3
    for value in ({"count": -1}, {"count": True}, {"count": 0, "unexpected": "x"}):
        client = mock_client(configured, lambda request: httpx.Response(
            200, headers={"Cache-Control": "no-store"}, json=value))
        with pytest.raises(CentralConnectionError, match="invalid_response"):
            client.legacy_prechecks_inflight()


def test_direct_worker_authentication_rejects_redirect_and_does_not_leak(configured):
    device = uuid4()
    worker_token = "ccw_" + "x" * 64
    hosts = []
    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(307, headers={"Location": "https://other.test/collect"})
    with pytest.raises(CentralConnectionError) as error:
        mock_client(configured, handler).authenticate_worker(device, worker_token)
    assert hosts == ["central.test"]
    assert worker_token not in str(error.value)


@pytest.mark.parametrize("status", [422, 503])
def test_complete_tree_is_explicit_and_unsupported_worker_fails_closed(configured, status):
    import json
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(status, json={"detail": "unavailable"})
    client = mock_client(configured, handler)
    with pytest.raises(CentralConnectionError) as error:
        client.submit_worker_precheck({"product_id": "lookup:test", "revision": 1, "attempts": 1},
            "1000005081", "商品", operation="tree", delivery="product", full_category_tree=True)
    assert error.value.reason == "upstream_unavailable"
    assert requests[0]["input"]["full_category_tree"] is True
    with pytest.raises(ValueError):
        client.submit_worker_precheck({"product_id": "lookup:test", "revision": 1, "attempts": 1},
            "1", "商品", operation="schema", full_category_tree=True)


@pytest.mark.parametrize("status", [422, 503])
def test_schema_metadata_is_explicit_and_unsupported_worker_fails_closed(configured, status):
    import json
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(status, json={"detail": "unavailable"})
    client = mock_client(configured, handler)
    with pytest.raises(CentralConnectionError) as error:
        client.submit_worker_precheck({"product_id": "lookup:test", "revision": 1, "attempts": 1},
            "1000010274", "商品", operation="schema", delivery="product", require_schema_metadata=True)
    assert error.value.reason == "upstream_unavailable"
    assert requests[0]["input"]["require_schema_metadata"] is True
    with pytest.raises(ValueError):
        client.submit_worker_precheck({"product_id": "lookup:test", "revision": 1, "attempts": 1},
            "1", "商品", operation="tree", require_schema_metadata=True)


@pytest.mark.parametrize("status", [422, 503])
def test_schema_hints_require_a_capable_worker_without_legacy_fallback(configured, status):
    import json
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(status, json={"detail": "unavailable"})
    client = mock_client(configured, handler)
    claim = {"product_id": "lookup:test", "revision": 1, "attempts": 1}
    with pytest.raises(CentralConnectionError) as error:
        client.submit_worker_precheck(claim, "1000010274", "商品", operation="schema",
                                      delivery="product", require_schema_hints=True)
    assert error.value.reason == "upstream_unavailable"
    assert len(requests) == 1 and requests[0]["input"]["require_schema_hints"] is True
    with pytest.raises(ValueError):
        client.submit_worker_precheck(claim, "1", "商品", operation="tree", require_schema_hints=True)


@pytest.mark.parametrize("status", [422, 503])
def test_schema_unit_rules_require_a_capable_worker_without_legacy_fallback(configured, status):
    import json
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(status, json={"detail": "unavailable"})
    client = mock_client(configured, handler)
    claim = {"product_id": "lookup:test", "revision": 1, "attempts": 1}
    with pytest.raises(CentralConnectionError) as error:
        client.submit_worker_precheck(claim, "1000009182", "商品", operation="schema",
                                      delivery="product", require_schema_unit_rules=True)
    assert error.value.reason == "upstream_unavailable"
    assert len(requests) == 1 and requests[0]["input"]["require_schema_unit_rules"] is True
    with pytest.raises(ValueError):
        client.submit_worker_precheck(claim, "1", "商品", operation="tree", require_schema_unit_rules=True)








def test_connection_failure_never_exposes_token_or_cookie(configured):
    def handler(request):
        raise httpx.ConnectError(APPLICATION_TOKEN + COOKIE_VALUE, request=request)

    client = mock_client(configured, handler)
    with pytest.raises(CentralConnectionError) as error:
        client.list_shops()
    assert error.value.reason == "upstream_unavailable"
    assert APPLICATION_TOKEN not in str(error.value) and COOKIE_VALUE not in str(error.value)


def test_rejects_redirects_without_sending_token_to_another_host(configured):
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(307, headers={"Location": "https://other.test/collect"})

    client = mock_client(configured, handler)
    with pytest.raises(CentralConnectionError, match="upstream_unavailable"):
        client.list_shops()
    assert hosts == ["central.test"]


@pytest.mark.parametrize("bad_url", ["http://central.test", "https://u:p@central.test",
                                    "https://central.test/path", "https://central.test/?q=secret"])
def test_rejects_insecure_or_unexpected_base_url_before_request(configured, bad_url):
    configured.central_application_base_url = bad_url
    client = mock_client(configured, lambda request: pytest.fail("unexpected network request"))
    with pytest.raises(CentralConnectionError, match="invalid_configuration"):
        client.list_shops()


def test_bad_or_reused_token_fails_closed_without_leaking(configured):
    configured.central_application_token_file.write_text(PRODUCT_TOKEN)
    client = mock_client(configured, lambda request: pytest.fail("unexpected network request"))
    with pytest.raises(CentralConnectionError) as error:
        client.list_shops()
    assert error.value.reason == "invalid_configuration"
    assert PRODUCT_TOKEN not in repr(error.value)


@pytest.mark.parametrize("response,reason", [
    (httpx.Response(401, text=COOKIE_VALUE), "authentication_failed"),
    (httpx.Response(503, text=COOKIE_VALUE), "upstream_unavailable"),
    (httpx.Response(200, text="invalid " + COOKIE_VALUE), "invalid_response"),
    (httpx.Response(200, content=b"a" * (1024 * 1024 + 1)), "invalid_response"),
])
def test_errors_are_bounded_and_never_expose_response_contents(configured, response, reason):
    client = mock_client(configured, lambda request: response)
    with pytest.raises(CentralConnectionError) as error:
        client.list_shops()
    assert error.value.reason == reason
    assert COOKIE_VALUE not in repr(error.value)


def test_connection_status_is_product_authenticated_and_only_returns_counts(configured, monkeypatch):
    ids = [uuid4() for _ in range(4)]
    payload = [shop(ids[0], status="valid"), shop(ids[1], status="captured"),
               shop(ids[2], status="invalid"), shop(ids[3], platform="pdd", status="valid")]
    client = mock_client(configured, lambda request: httpx.Response(200, json=payload))
    monkeypatch.setenv("BACKEND_API_TOKEN", PRODUCT_TOKEN)
    monkeypatch.delenv("BACKEND_API_TOKEN_FILE", raising=False)
    monkeypatch.setenv("BACKEND_RPA_API_TOKEN", RPA_TOKEN)
    monkeypatch.delenv("BACKEND_RPA_API_TOKEN_FILE", raising=False)
    get_settings.cache_clear()
    app = create_application()
    app.dependency_overrides[get_central_client] = lambda: client
    try:
        with TestClient(app) as api:
            assert api.get("/api/v1/central/status").status_code == 401
            assert api.get("/api/v1/central/status", headers={"Authorization": f"Bearer {RPA_TOKEN}"}).status_code == 401
            response = api.get("/api/v1/central/status", headers={"Authorization": f"Bearer {PRODUCT_TOKEN}"})
            assert response.status_code == 200
            assert response.json() == {"state": "connected", "authorized_shop_count": 4,
                                       "eligible_douyin_shop_count": 2, "reason": None}
            assert response.headers["Cache-Control"] == "no-store"
            assert str(ids[0]) not in response.text and APPLICATION_TOKEN not in response.text
            assert COOKIE_VALUE not in response.text and "测试店铺" not in response.text
            # There is deliberately no browser or RPA endpoint that returns a Session.
            assert api.get(f"/api/v1/central/shops/{ids[0]}/session",
                           headers={"Authorization": f"Bearer {PRODUCT_TOKEN}"}).status_code == 404
    finally:
        get_settings.cache_clear()


def test_disabled_connection_reports_unknown_counts_without_calling_network(monkeypatch):
    monkeypatch.setenv("BACKEND_API_TOKEN", PRODUCT_TOKEN)
    monkeypatch.delenv("BACKEND_API_TOKEN_FILE", raising=False)
    monkeypatch.delenv("BACKEND_CENTRAL_APPLICATION_ENABLED", raising=False)
    get_settings.cache_clear()
    try:
        with TestClient(create_application()) as api:
            response = api.get("/api/v1/central/status", headers={"Authorization": f"Bearer {PRODUCT_TOKEN}"})
            assert response.json() == {"state": "not_configured", "authorized_shop_count": None,
                                       "eligible_douyin_shop_count": None, "reason": None}
    finally:
        get_settings.cache_clear()


def test_bad_optional_configuration_does_not_break_product_or_rpa(monkeypatch, tmp_path):
    monkeypatch.setenv("BACKEND_API_TOKEN", PRODUCT_TOKEN)
    monkeypatch.delenv("BACKEND_API_TOKEN_FILE", raising=False)
    monkeypatch.setenv("BACKEND_RPA_API_TOKEN", RPA_TOKEN)
    monkeypatch.delenv("BACKEND_RPA_API_TOKEN_FILE", raising=False)
    monkeypatch.setenv("BACKEND_CENTRAL_APPLICATION_ENABLED", "true")
    monkeypatch.setenv("BACKEND_CENTRAL_APPLICATION_BASE_URL", "http://not-allowed.test")
    monkeypatch.setenv("BACKEND_CENTRAL_APPLICATION_TOKEN_FILE", str(tmp_path / "missing"))
    get_settings.cache_clear()
    try:
        with TestClient(create_application()) as api:
            headers = {"Authorization": f"Bearer {PRODUCT_TOKEN}"}
            status = api.get("/api/v1/central/status", headers=headers)
            assert status.json() == {"state": "unavailable", "authorized_shop_count": None,
                                     "eligible_douyin_shop_count": None, "reason": "invalid_configuration"}
            assert api.get("/api/v1/capabilities", headers=headers).status_code == 200
            assert api.get("/rpa/v1/product-groups").status_code == 401
            assert api.get("/health").status_code == 200
    finally:
        get_settings.cache_clear()


def test_invalid_optional_switch_does_not_disable_other_apis(monkeypatch):
    monkeypatch.setenv("BACKEND_API_TOKEN", PRODUCT_TOKEN)
    monkeypatch.delenv("BACKEND_API_TOKEN_FILE", raising=False)
    monkeypatch.setenv("BACKEND_CENTRAL_APPLICATION_ENABLED", "invalid-flag")
    get_settings.cache_clear()
    try:
        with TestClient(create_application()) as api:
            headers = {"Authorization": f"Bearer {PRODUCT_TOKEN}"}
            status = api.get("/api/v1/central/status", headers=headers)
            assert status.json()["state"] == "unavailable"
            assert status.json()["reason"] == "invalid_configuration"
            assert api.get("/api/v1/capabilities", headers=headers).status_code == 200
            assert api.get("/health").status_code == 200
    finally:
        get_settings.cache_clear()
