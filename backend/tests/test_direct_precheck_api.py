from concurrent.futures import ThreadPoolExecutor
from threading import Event
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_application
from app.modules.category_lookup.cache import CategoryCache
from app.modules.central.client import CentralConnectionError, CentralDeviceShop, CentralPrecheckExecutorShop
from app.modules.prechecks.direct_store import DirectTaskStore
from app.modules.prechecks.runner import PrecheckRunner
from app.modules.prechecks import direct_api


def setup(tmp_path, monkeypatch, *, requested_shop=False, operation="schema", params=None):
    settings = Settings(_env_file=None, worker_precheck_enabled=True, direct_worker_precheck_enabled=True,
                        auto_precheck_enabled=True, category_cache_file=tmp_path / "cache.sqlite3")
    device = uuid4()
    token = "ccw_" + "x" * 64
    shop_id = uuid4()
    calls = []
    class Central:
        def __init__(self, _): pass
        def authenticate_worker(self, identity, value):
            assert identity == device and value == token
            calls.append("identity")
        def authenticate_workstation(self, identity, value):
            self.authenticate_worker(identity, value)
        def legacy_prechecks_inflight(self):
            calls.append("legacy")
            return 0
        def list_device_shops(self):
            calls.append("directory")
            return [CentralDeviceShop(device_id=device, local_shop_id="local", platform_shop_id="123",
                shop_id=shop_id, display_name="fixture", platform="douyin", session_status="valid",
                session_revision="a" * 64, worker_version="0.5.27", capability_version="2.0.3")]
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings)
    monkeypatch.setattr(direct_api, "CentralApplicationClient", Central)
    received = []
    monkeypatch.setattr(direct_api, "receive_lookup_result", lambda *args: received.append(args))
    product_id = "lookup:" + uuid4().hex
    task_id = DirectTaskStore(settings.category_cache_file).enqueue(
        product_id=product_id, revision=1, operation=operation,
        params=params or {"category_id": "123", "title": "fixture"},
        requested_shop=str(shop_id) if requested_shop else None)
    headers = {"Authorization": "Bearer " + token, "X-Device-ID": str(device)}
    return TestClient(create_application()), task_id, headers, calls, received, device


@pytest.mark.parametrize("full", [False, True])
def test_tree_claim_keeps_the_exact_tree_scope(tmp_path, monkeypatch, full):
    client, task_id, headers, *_ = setup(tmp_path, monkeypatch, operation="tree",
        params={"category_id": "123", "title": "fixture", "full_category_tree": full})
    response = client.post("/api/v1/direct-precheck-worker/claim", headers=headers)
    assert response.status_code == 200
    assert response.json()["task_id"] == task_id
    assert response.json()["input"]["operation"] == "tree"
    assert response.json()["input"]["full_category_tree"] is full


def test_signer_outage_requeues_without_marking_session_invalid(tmp_path, monkeypatch):
    client, task_id, headers, _, received, device = setup(tmp_path, monkeypatch)
    task = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
    headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
    terminal = {"status": "failed", "error_code": "SIGNER_UNAVAILABLE", "error_message": "暂不可用",
                "result": {"kind": "douyin.category_schema", "category_id": "123", "device_id": str(device),
                           "local_shop_id": "local", "platform_shop_id": "123", "http_status": None,
                           "platform_code": None, "error_stage": "signer", "safe_error_code": "SIGNER_UNAVAILABLE"}}
    response = client.post(f"/api/v1/direct-precheck-worker/{task_id}/result", headers=headers, json=terminal)
    assert response.status_code == 200 and response.json()["accepted"] is True
    assert not received
    assert client.post("/api/v1/direct-precheck-worker/claim", headers=headers).status_code == 204


def test_claim_renew_and_result_are_direct(tmp_path, monkeypatch):
    client, task_id, headers, calls, received, device = setup(tmp_path, monkeypatch)
    claimed = client.post("/api/v1/direct-precheck-worker/claim", headers=headers)
    assert claimed.status_code == 200
    task = claimed.json()
    assert task["task_id"] == task_id and task["result_delivery"] == "product_direct"
    headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
    calls.clear()
    assert client.post(f"/api/v1/direct-precheck-worker/{task_id}/renew", headers=headers).status_code == 200
    terminal = {"status": "success", "result": {"kind": "douyin.category_schema", "category_id": "123",
        "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123", "items": [],
        "http_status": 200, "platform_code": 0}, "error_code": None, "error_message": None}
    body = json.dumps(terminal, sort_keys=True, separators=(",", ":")).encode()
    result = client.post(f"/api/v1/direct-precheck-worker/{task_id}/result", headers=headers, content=body)
    assert result.status_code == 200 and result.json()["accepted"] is True
    assert client.post(f"/api/v1/direct-precheck-worker/{task_id}/result", headers=headers, content=body).status_code == 200
    assert len(received) == 1
    assert calls == []  # renewal and result do not call the center


def test_direct_claim_rejects_missing_or_unapproved_device_credential(tmp_path, monkeypatch):
    client, _, headers, calls, _, _ = setup(tmp_path, monkeypatch)
    assert client.post("/api/v1/direct-precheck-worker/claim").status_code == 401
    central = direct_api.CentralApplicationClient

    def reject(_self, _identity, _token):
        raise CentralConnectionError("worker_denied")

    monkeypatch.setattr(central, "authenticate_worker", reject)
    response = client.post("/api/v1/direct-precheck-worker/claim", headers=headers)
    assert response.status_code == 403
    assert headers["Authorization"] not in response.text
    assert calls == []


def test_workstation_claim_requires_explicit_cutover_and_current_authorized_instance(tmp_path, monkeypatch):
    client, task_id, headers, _, _, device = setup(tmp_path, monkeypatch)
    settings = direct_api.get_settings().model_copy(update={"native_workstation_precheck_enabled": True})
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings)
    central = direct_api.CentralApplicationClient
    instance = uuid4()
    old = central.list_device_shops(None)[0].model_dump(mode="json")
    old.pop("worker_version")
    row = CentralPrecheckExecutorShop(**old, executor_kind="workstation", executor_version="0.6.0-dev.109",
                                      instance_id=instance, generation=4)
    monkeypatch.setattr(central, "list_precheck_executor_shops", lambda _, scope, kind: [row], raising=False)
    native_headers = {**headers, "X-Precheck-Instance": str(instance), "X-Precheck-Generation": "4"}
    path = "/api/v1/direct-precheck-workstation/claim"
    assert client.post(path, headers=native_headers).status_code == 204
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings.model_copy(
        update={"direct_workstation_precheck_devices": str(device)}))
    assert client.post("/api/v1/direct-precheck-worker/claim", headers=headers).status_code == 204
    assert client.post(path, headers={**native_headers, "X-Precheck-Generation": "3"}).status_code == 204
    assert client.post(path, headers={**native_headers, "X-Precheck-Instance": str(uuid4())}).status_code == 204
    assert client.post(path, headers={**native_headers, "X-Precheck-Generation": "0"}).status_code == 422
    claim = client.post(path, headers=native_headers)
    assert claim.status_code == 200 and claim.json()["task_id"] == task_id
    assert claim.json()["input"]["session_revision"] == "a" * 64
    attempt = claim.json()["direct_attempt"]
    stored = DirectTaskStore(settings.category_cache_file).current(task_id, device_id=str(device),
              credential_hash=hashlib.sha256(headers["Authorization"][7:].encode()).hexdigest(),
              attempt=attempt)
    assert stored["executor_kind"] == "workstation" and stored["instance_id"] == str(instance)
    assert stored["generation"] == 4
    native_headers["X-Precheck-Attempt"] = str(attempt)
    assert client.post(f"/api/v1/direct-precheck-workstation/{task_id}/renew", headers=native_headers).status_code == 200
    terminal = {"status": "success", "result": {"kind": "douyin.category_schema", "category_id": "123",
        "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123", "items": [],
        "http_status": 200, "platform_code": 0}, "error_code": None, "error_message": None}
    path = f"/api/v1/direct-precheck-workstation/{task_id}/result"
    assert client.post(path, headers=native_headers, json=terminal).status_code == 200


@pytest.mark.parametrize("also_default", [False, True])
def test_explicit_workstation_schema_isolated_from_shared_shop(tmp_path, monkeypatch, also_default):
    from app.core.config import get_settings
    from app.core.security import access
    from app.modules.central.client import CentralApplicationClient

    device, instance, shop = uuid4(), uuid4(), uuid4()
    key = uuid4().hex
    settings = Settings(_env_file=None, api_token=key, native_workstation_precheck_enabled=True,
                        direct_workstation_precheck_targeted_devices=str(device),
                        direct_workstation_precheck_devices=str(device) if also_default else "",
                        direct_workstation_legacy_queue_drained=True, douyin_category_lookup_enabled=True,
                        sku_rule_precheck_enabled=True, category_cache_file=tmp_path / "cache.sqlite3")
    row = CentralPrecheckExecutorShop(device_id=device, local_shop_id="local", platform_shop_id="123",
            shop_id=shop, display_name="test", platform="douyin", session_status="valid",
            session_revision="a" * 64, executor_kind="workstation", executor_version="0.6.0-mac.3",
            capability_version="2.0.3", instance_id=instance, generation=2)
    monkeypatch.setattr(CentralApplicationClient, "list_precheck_executor_shops", lambda *args: [row])
    monkeypatch.setattr(CentralApplicationClient, "authenticate_workstation", lambda *args: None)
    monkeypatch.setattr(access, "get_settings", lambda: settings)
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings)
    def no_shared_update(*args, **kwargs):
        pytest.fail("a targeted read must not replace the shared SKU cache")
    monkeypatch.setattr(CategoryCache, "reserve_douyin_sku", no_shared_update)
    monkeypatch.setattr(CategoryCache, "put_douyin_sku", no_shared_update)
    store = DirectTaskStore(settings.category_cache_file)
    pending = store.enqueue(product_id="lookup:" + uuid4().hex, revision=1, operation="schema",
                            params={"category_id": "123", "title": "fixture"})
    queued = Event()
    original = DirectTaskStore.enqueue
    def notify(self, **kwargs):
        result = original(self, **kwargs)
        queued.set()
        return result
    monkeypatch.setattr(DirectTaskStore, "enqueue", notify)
    app = create_application()
    app.dependency_overrides[get_settings] = lambda: settings
    route = f"/api/v1/category-lookup/workstations/{device}/schema"
    dispatch = "/api/v1/direct-precheck-workstation"
    data = {"shopId": str(shop), "categoryId": "123"}
    auth = {"Authorization": "Bearer " + key}
    headers = {"Authorization": "Bearer " + uuid4().hex, "X-Device-ID": str(device),
               "X-Precheck-Instance": str(instance), "X-Precheck-Generation": "2"}
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        assert client.post(route, json=data).status_code == 401
        assert client.post(route.replace(str(device), str(uuid4())), headers=auth, json=data).status_code == 403
        assert client.post(route, headers=auth, json={**data, "shopId": str(uuid4())}).status_code == 403
        if also_default:
            ordinary = client.post(dispatch + "/claim", headers=headers).json()
            assert ordinary["task_id"] == pending
        assert client.post(dispatch + "/claim", headers=headers).status_code == 204
        future = pool.submit(client.post, route, headers=auth, json=data)
        assert queued.wait(timeout=5)
        stale = {**headers, "X-Precheck-Generation": "1"}
        assert client.post(dispatch + "/claim", headers=stale).status_code == 204
        task = client.post(dispatch + "/claim", headers=headers).json()
        assert task["task_id"] != pending and task["input"]["local_shop_id"] == "local"
        headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
        receipt = f"{dispatch}/{task['task_id']}/result"
        body = {"status": "success", "error_code": None, "error_message": None,
                "result": {"kind": "douyin.category_schema", "category_id": "123",
                           "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123",
                           "items": [{"id": "1", "label": "材质", "required": True}],
                           "http_status": 200, "platform_code": 0}}
        for _ in range(2):
            assert client.post(receipt, headers=headers, json=body).json()["accepted"] is True
        result = future.result(timeout=5)
        assert result.status_code == 200 and result.json()["attributes"][0]["label"] == "材质"
        assert client.post(dispatch + "/claim", headers=headers).status_code == 204


def test_cutover_does_not_drop_old_lease_or_receipt(tmp_path, monkeypatch):
    client, task_id, headers, _, received, device = setup(tmp_path, monkeypatch)
    settings = direct_api.get_settings()
    claim = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings.model_copy(
        update={"direct_workstation_precheck_devices": str(device)}))
    headers["X-Precheck-Attempt"] = str(claim["direct_attempt"])
    assert client.post(f"/api/v1/direct-precheck-worker/{task_id}/renew", headers=headers).status_code == 200
    terminal = {"status": "success", "result": {"kind": "douyin.category_schema", "category_id": "123",
        "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123", "items": [],
        "http_status": 200, "platform_code": 0}, "error_code": None, "error_message": None}
    path = f"/api/v1/direct-precheck-worker/{task_id}/result"
    assert client.post(path, headers=headers, json=terminal).status_code == 200
    assert client.post(path, headers=headers, json=terminal).status_code == 200
    assert len(received) == 1


def test_drained_workstation_claim_does_not_depend_on_retired_central_queue(tmp_path, monkeypatch):
    client, task_id, headers, _, _, device = setup(tmp_path, monkeypatch)
    settings = direct_api.get_settings()
    central = direct_api.CentralApplicationClient
    instance = uuid4()
    row = central.list_device_shops(None)[0].model_dump(mode="json")
    row.pop("worker_version")
    row = CentralPrecheckExecutorShop(**row, executor_kind="workstation", executor_version="0.6.0-dev.109",
                                     instance_id=instance, generation=1)
    monkeypatch.setattr(central, "list_precheck_executor_shops", lambda _, scope, kind: [row], raising=False)
    def unavailable(_):
        raise CentralConnectionError("upstream_unavailable")
    monkeypatch.setattr(central, "legacy_prechecks_inflight", unavailable)
    configured = settings.model_copy(update={"direct_workstation_precheck_devices": str(device),
                                             "native_workstation_precheck_enabled": True})
    monkeypatch.setattr(direct_api, "get_settings", lambda: configured)
    native = {**headers, "X-Precheck-Instance": str(instance), "X-Precheck-Generation": "1"}
    path = "/api/v1/direct-precheck-workstation/claim"
    assert client.post(path, headers=native).status_code == 503
    monkeypatch.setattr(direct_api, "get_settings", lambda: configured.model_copy(
        update={"direct_workstation_legacy_queue_drained": True}))
    claim = client.post(path, headers=native)
    assert claim.status_code == 200 and claim.json()["task_id"] == task_id


def test_native_claim_and_receipt_work_with_both_legacy_switches_disabled(tmp_path, monkeypatch):
    client, task_id, headers, _, received, device = setup(tmp_path, monkeypatch)
    settings = direct_api.get_settings()
    central = direct_api.CentralApplicationClient
    instance = uuid4()
    row = central.list_device_shops(None)[0].model_dump(mode="json")
    row.pop("worker_version")
    row = CentralPrecheckExecutorShop(**row, executor_kind="workstation", executor_version="0.6.0-dev.109",
                                     instance_id=instance, generation=1)
    monkeypatch.setattr(central, "list_precheck_executor_shops", lambda _, scope, kind: [row], raising=False)
    configured = settings.model_copy(update={"worker_precheck_enabled": False, "direct_worker_precheck_enabled": False,
        "native_workstation_precheck_enabled": True, "direct_workstation_precheck_devices": str(device),
        "direct_workstation_legacy_queue_drained": True})
    monkeypatch.setattr(direct_api, "get_settings", lambda: configured)
    native = {**headers, "X-Precheck-Instance": str(instance), "X-Precheck-Generation": "1"}
    assert client.post("/api/v1/direct-precheck-worker/claim", headers=headers).status_code == 404
    claim = client.post("/api/v1/direct-precheck-workstation/claim", headers=native)
    assert claim.status_code == 200 and claim.json()["task_id"] == task_id
    native["X-Precheck-Attempt"] = str(claim.json()["direct_attempt"])
    terminal = {"status": "success", "result": {"kind": "douyin.category_schema", "category_id": "123",
        "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123", "items": [],
        "http_status": 200, "platform_code": 0}, "error_code": None, "error_message": None}
    assert client.post(f"/api/v1/direct-precheck-workstation/{task_id}/result", headers=native, json=terminal).status_code == 200
    assert len(received) == 1


def test_existing_assignment_rejects_a_different_device_credential(tmp_path, monkeypatch):
    client, task_id, headers, _, _, _ = setup(tmp_path, monkeypatch)
    task = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
    headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
    headers["Authorization"] = "Bearer ccw_" + "y" * 64
    assert client.post(f"/api/v1/direct-precheck-worker/{task_id}/renew", headers=headers).status_code == 409
    terminal = {"status": "failed", "result": None, "error_code": "FIXTURE", "error_message": "fixture"}
    assert client.post(f"/api/v1/direct-precheck-worker/{task_id}/result", headers=headers,
                       json=terminal).status_code == 409


def test_expired_session_replay_does_not_apply_or_redispatch_twice(tmp_path, monkeypatch):
    client, task_id, headers, _, received, device = setup(tmp_path, monkeypatch)
    task = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
    headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
    terminal = {"status": "failed", "result": {"kind": "douyin.category_schema", "category_id": "123",
        "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123",
        "error_stage": "session", "safe_error_code": "SHOP_SESSION_EXPIRED", "http_status": None,
        "platform_code": None}, "error_code": "SHOP_SESSION_EXPIRED", "error_message": "expired"}
    body = json.dumps(terminal, sort_keys=True, separators=(",", ":")).encode()
    path = f"/api/v1/direct-precheck-worker/{task_id}/result"
    assert client.post(path, headers=headers, content=body).json()["accepted"] is True
    assert client.post(path, headers=headers, content=body).json()["accepted"] is True
    assert received == []


def test_explicit_shop_lookup_preserves_session_expired_result(tmp_path, monkeypatch):
    client, task_id, headers, _, received, device = setup(tmp_path, monkeypatch, requested_shop=True)
    task = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
    headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
    terminal = {"status": "failed", "result": {"kind": "douyin.category_schema", "category_id": "123",
        "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123",
        "error_stage": "session", "safe_error_code": "SHOP_SESSION_EXPIRED", "http_status": 401,
        "platform_code": None}, "error_code": "SHOP_SESSION_EXPIRED", "error_message": "expired"}
    response = client.post(f"/api/v1/direct-precheck-worker/{task_id}/result", headers=headers, json=terminal)
    assert response.status_code == 200 and response.json()["accepted"] is True
    assert len(received) == 1 and received[0][2].error_code == "SHOP_SESSION_EXPIRED"


def test_retired_sign_endpoint_is_not_exposed(tmp_path, monkeypatch):
    client, task_id, headers, _, _, _ = setup(tmp_path, monkeypatch)
    task = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
    headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
    response = client.post(f"/api/v1/direct-precheck-worker/{task_id}/sign", headers=headers,
                           json={"user_agent": "synthetic", "cookie": "synthetic-private-cookie"})
    assert response.status_code == 404
    assert "synthetic-private-cookie" not in response.text


def test_new_claim_waits_until_legacy_tasks_are_settled(tmp_path, monkeypatch):
    client, task_id, headers, calls, _, _ = setup(tmp_path, monkeypatch)
    central = direct_api.CentralApplicationClient
    monkeypatch.setattr(central, "legacy_prechecks_inflight", lambda self: 1)
    assert client.post("/api/v1/direct-precheck-worker/claim", headers=headers).status_code == 204
    assert "directory" not in calls
    monkeypatch.setattr(central, "legacy_prechecks_inflight", lambda self: 0)
    response = client.post("/api/v1/direct-precheck-worker/claim", headers=headers)
    assert response.status_code == 200 and response.json()["task_id"] == task_id


def test_draining_stops_claims_and_disabling_still_accepts_leased_results(tmp_path, monkeypatch):
    client, task_id, headers, _, received, device = setup(tmp_path, monkeypatch)
    settings = direct_api.get_settings()
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings.model_copy(update={"direct_worker_precheck_drain": True}))
    assert client.post("/api/v1/direct-precheck-worker/claim", headers=headers).status_code == 204
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings)
    task = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
    headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings.model_copy(update={"direct_worker_precheck_enabled": False}))
    assert client.post("/api/v1/direct-precheck-worker/claim", headers=headers).status_code == 404
    terminal = {"status": "success", "result": {"kind": "douyin.category_schema", "category_id": "123",
        "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123", "items": [],
        "http_status": 200, "platform_code": 0}, "error_code": None, "error_message": None}
    response = client.post(f"/api/v1/direct-precheck-worker/{task_id}/result", headers=headers, json=terminal)
    assert response.status_code == 200 and response.json()["accepted"] is True
    assert len(received) == 1


def test_product_result_uses_product_queue_without_center_task_lookup(tmp_path, monkeypatch):
    client, _, headers, calls, _, device = setup(tmp_path, monkeypatch)
    settings = direct_api.get_settings()
    task_id = DirectTaskStore(settings.category_cache_file).enqueue(
        product_id="product-1", revision=7, operation="schema", params={"category_id": "123", "title": "fixture"})
    class Queue:
        def __init__(self, _): pass
        def results(self, _): return [{"productId": "product-1", "revision": 7, "state": "running"}]
    accepted = []
    class Runner:
        def __init__(self, *_): pass
        def accept_worker_delivery(self, context, terminal, digest, body=None):
            accepted.append((context.product_id, context.revision, terminal.status, digest))
            return True
    monkeypatch.setattr(direct_api, "get_database_engine", lambda: object())
    monkeypatch.setattr(direct_api, "PrecheckQueue", Queue)
    monkeypatch.setattr(direct_api, "PrecheckRunner", Runner)
    # The setup lookup may be claimed first; finish it and claim the product.
    for _ in range(2):
        task = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
        if task["task_id"] == task_id:
            break
    assert task["task_id"] == task_id
    headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
    calls.clear()
    terminal = {"status": "success", "result": {"kind": "douyin.category_schema", "category_id": "123",
        "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123", "items": [],
        "http_status": 200, "platform_code": 0}, "error_code": None, "error_message": None}
    response = client.post(f"/api/v1/direct-precheck-worker/{task_id}/result", headers=headers, json=terminal)
    assert response.status_code == 200 and response.json()["accepted"] is True
    assert accepted[0][:3] == ("product-1", 7, "success")
    assert calls == []


@pytest.mark.parametrize("sku_case", ["standard", "missing", "custom_types"])
def test_direct_product_delivery_runs_sku_check_without_cross_shop_fallback(tmp_path, monkeypatch, sku_case):
    include_sku = sku_case != "missing"
    client, _, headers, _, _, device = setup(tmp_path, monkeypatch)
    settings = direct_api.get_settings().model_copy(update={"sku_rule_precheck_enabled": True})
    monkeypatch.setattr(direct_api, "get_settings", lambda: settings)
    product_id, category_id, revision = "12345678", "1000001535", 7
    task_id = DirectTaskStore(settings.category_cache_file).enqueue(
        product_id=product_id, revision=revision, operation="schema",
        params={"category_id": category_id, "title": "fixture"})
    cache = CategoryCache(settings.category_cache_file)
    rule = {"items": [{"required": True, "additions": {"cp_id": 4704, "name": "Size",
        "ui_type": "cascader_multi_select", "property_values": [
            {"cp_id": 4704, "cpv_id": 38314, "value": "M", "is_leaf": True}]}}], "additions": {}}
    cache.reserve_douyin_sku(category_id, "other-product", 1)
    assert cache.put_douyin_sku("other-shop", category_id, "other-product", 1, rule)
    cache.reserve_douyin_sku(category_id, product_id, revision)

    class Queue:
        def __init__(self, _): pass
        def results(self, _): return [{"productId": product_id, "revision": revision, "state": "running"}]

    detail = {"product": {"source_platform": "douyin", "title": "fixture", "title_status": "商品库已修改",
                          "main_image_url": "https://example.invalid/main.jpg"}, "images": [],
              "skus": [{"current_price": "9.90"}], "sourceCategoryId": category_id,
              "sourceAttributes": [], "targetCategory": [], "targetAttributes": []}
    snapshot = {"category": [{"id": category_id}],
                "specGroups": [{"name": "Size", "values": [{"id": "own", "name": "M"}]}]}
    if sku_case == "custom_types":
        # Direct Worker delivery must retain the latest platform rules for
        # custom specification types, not just standard SKU options.
        rule = {"required": True, "available": True, "hidden": False,
                "additions": {"support_diy": True, "spec_limit": 3, "spec_single_limit": 200,
                    "spec_value_limit": 450, "spec_item_len_limit": 64, "spec_value_len_limit": 64},
                "items": [{"required": False, "available": True, "hidden": False,
                    "additions": {"cp_id": 2989, "name": "尺码", "support_diy": True,
                        "ui_type": "select", "property_values": [
                            {"cp_id": 2989, "cpv_id": 38314, "value": "均码", "is_leaf": True}]}}]}
        snapshot = {"category": [{"id": category_id}],
                    "specGroups": [{"name": "颜色", "values": [{"id": "red", "name": "红色"}]},
                                   {"name": "款式", "values": [{"id": "style", "name": "带护颈"}]}],
                    "skus": [{"specIds": ["red", "style"], "price": "10"}]}
    repository = Mock(detail=Mock(return_value=detail), edit_snapshot=Mock(return_value=snapshot))
    runner = object.__new__(PrecheckRunner)
    runner.service = SimpleNamespace(settings=settings, repository=repository)
    runner.central, runner.lookup, runner.queue = Mock(), None, Mock()
    runner.queue.claim_worker_result.return_value = ("claimed", {"product_id": product_id,
                                                                  "revision": revision, "attempts": 1})
    runner.queue.complete.return_value = True
    monkeypatch.setattr(direct_api, "PrecheckQueue", Queue)
    monkeypatch.setattr(direct_api, "get_database_engine", lambda: object())
    monkeypatch.setattr(direct_api, "PrecheckRunner", lambda *_: runner)

    # Drain the initial synthetic interactive task before claiming the product.
    for _ in range(2):
        task = client.post("/api/v1/direct-precheck-worker/claim", headers=headers).json()
        headers["X-Precheck-Attempt"] = str(task["direct_attempt"])
        if task["task_id"] == task_id:
            break
        initial = {"status": "success", "result": {"kind": "douyin.category_schema", "category_id": "123",
            "device_id": str(device), "local_shop_id": "local", "platform_shop_id": "123", "items": [],
            "http_status": 200, "platform_code": 0}, "error_code": None, "error_message": None}
        assert client.post(f"/api/v1/direct-precheck-worker/{task['task_id']}/result",
                           headers=headers, json=initial).status_code == 200
    else:
        pytest.fail("synthetic product task was not claimed")

    result = {"kind": "douyin.category_schema", "category_id": category_id, "device_id": str(device),
              "local_shop_id": "local", "platform_shop_id": "123", "items": [],
              "http_status": 200, "platform_code": 0}
    if include_sku:
        result["sku_rules"] = rule
    terminal = {"status": "success", "result": result, "error_code": None, "error_message": None}
    path = f"/api/v1/direct-precheck-worker/{task_id}/result"
    first = client.post(path, headers=headers, json=terminal)
    replay = client.post(path, headers=headers, json=terminal)
    assert first.status_code == replay.status_code == 200
    assert first.json()["accepted"] and replay.json()["accepted"]
    assert runner.queue.complete.call_count == 1
    saved = runner.queue.complete.call_args.args[1]
    assert saved["skuCheck"]["status"] == ("verified" if include_sku else "unknown")
    if sku_case == "custom_types":
        assert [item["platformName"] for item in saved["skuCheck"]["dimensions"]] == ["颜色", "款式"]
        assert all(item["allowCustom"] is True for item in saved["skuCheck"]["dimensions"])
    shop_id = str(uuid5(NAMESPACE_URL, "ecommerce-worker:douyin:123"))
    assert cache.fresh_douyin_sku_rule(shop_id, category_id) == (rule if include_sku else None)
