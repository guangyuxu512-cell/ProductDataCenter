import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
import pytest

from app.core.config import Settings
from app.modules.central.client import CentralApplicationClient, CentralConnectionError
from app.modules.prechecks.runner import PrecheckRunner


TASK_ID = UUID("8e55252f-5035-40b2-9673-d990a8f6e001")
TOKEN = "synthetic-central-token-0123456789abcdef"


@pytest.fixture
def settings(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN, encoding="ascii")
    return Settings(_env_file=None, central_application_enabled=True,
                    central_application_base_url="https://central.test",
                    central_application_token_file=token_file,
                    worker_precheck_enabled=True)


def detail(*, edited=True):
    return {"product": {"source_platform": "douyin", "title": "测试商品",
                        "title_status": "商品库已修改" if edited else "采集完成",
                        "main_image_url": "https://example.invalid/main.jpg"},
            "images": [], "skus": [{"current_price": "9.90"}],
            "sourceCategoryId": "1000001535", "sourceAttributes": [],
            "targetCategory": [], "targetAttributes": []}


def success_result(items=None):
    return {"kind": "douyin.category_schema", "category_id": "1000001535",
            "device_id": "device-1", "local_shop_id": "local-1", "platform_shop_id": "shop-1",
            "http_status": 200, "platform_code": 0, "items": items or []}


def make_runner(settings, handler, product_detail=None):
    runner = object.__new__(PrecheckRunner)
    runner.central = CentralApplicationClient(settings, transport=httpx.MockTransport(handler))
    runner.lookup = None
    runner.worker_precheck_enabled = True
    runner.service = SimpleNamespace(repository=Mock(detail=Mock(return_value=product_detail or detail())))
    runner.queue = Mock()
    runner.queue.complete.return_value = True
    return runner


def delivery_context(revision=7):
    return SimpleNamespace(task_id=TASK_ID, product_id="12345678", revision=revision,
                           device_id="device-1", category_id="1000001535",
                           local_shop_id="local-1", platform_shop_id="shop-1")


def test_submit_once_then_direct_result_uses_product_rules(settings):
    requests = []
    items = [{"id": "brand", "label": "品牌", "required": True, "type": "text"}]

    def handler(request):
        assert request.headers["X-Application-ID"] == "product-library"
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        assert request.url.path.startswith("/internal/applications/v1/worker-prechecks")
        assert request.method == "POST"  # no result polling
        requests.append(json.loads(request.content))
        return httpx.Response(202, json={"task_id": str(TASK_ID), "status": "pending"})

    runner = make_runner(settings, handler)
    claim = {"product_id": "12345678", "revision": 7, "attempts": 1}
    with patch("app.modules.prechecks.service.schema_auto", side_effect=AssertionError("unexpected direct request")):
        runner.process(claim)
        runner.queue.claim_worker_result.return_value = ("claimed", claim)
        assert runner.accept_worker_delivery(delivery_context(),
            SimpleNamespace(status="success", result=success_result(items)), "a" * 64)
    assert len(requests) == 1 and requests[0]["delivery"] == "product"
    assert requests[0]["input"] == {"category_id": "1000001535", "title": "测试商品",
                                     "require_schema_metadata": True}
    runner.queue.wait_for_worker.assert_called_once_with(claim)
    result_claim, result = runner.queue.complete.call_args.args
    assert result_claim == claim
    assert result["status"] == "needs_completion" and result["issues"] == ["品牌未填写"]


def test_legacy_dispatch_waits_for_direct_assignments_during_rollback(settings):
    runner = make_runner(settings, lambda request: pytest.fail("must not dispatch while direct task is active"))
    runner.direct_dispatch_fence = Mock()
    runner.direct_dispatch_fence.has_active_assignments.return_value = True
    claim = {"product_id": "12345678", "revision": 7, "attempts": 1}
    runner.process(claim)
    runner.queue.defer_worker.assert_called_once_with(claim, unavailable=True)
    runner.queue.complete.assert_not_called()


def test_completed_worker_precheck_invalidates_changed_category_form(settings, tmp_path):
    from app.modules.category_lookup.cache import CategoryCache
    from app.modules.prechecks.worker_schema import read_worker_schema
    settings = settings.model_copy(update={"category_cache_file": tmp_path / "cache.sqlite3"})
    runner = make_runner(settings, lambda request: httpx.Response(500))
    runner.lookup = SimpleNamespace(settings=settings)
    claim = {"product_id": "12345678", "revision": 7, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    item = {"id": "12", "label": "材质", "required": True, "type": "text"}
    live = read_worker_schema(success_result([item]), expected_category_id="1000001535")
    fields = [field.model_dump(mode="json") for field in live.attributes]
    shop = str(uuid5(NAMESPACE_URL, "ecommerce-worker:douyin:shop-1"))
    cache = CategoryCache(settings.category_cache_file)
    cache.put("schema", shop, "1000001535", [{**fields[0], "required": False}])
    assert runner.accept_worker_delivery(delivery_context(),
        SimpleNamespace(status="success", result=success_result([item])), "a" * 64)
    runner.queue.complete.assert_called_once()
    assert cache.get("schema", shop, "1000001535") is None


def test_original_precheck_consumes_direct_douyin_sku_without_changing_product(settings, tmp_path):
    from app.modules.category_lookup.cache import CategoryCache
    settings = settings.model_copy(update={"category_cache_file": tmp_path / "cache.sqlite3",
                                          "sku_rule_precheck_enabled": True})
    runner = make_runner(settings, lambda request: httpx.Response(202, json={"task_id": str(TASK_ID), "status": "pending"}))
    runner.service.settings = settings
    source = {"sourceCategoryId": "1000001535", "category": [], "specGroups": [
        {"name": "尺码大小", "values": [{"id": "own-id", "name": "均码"}]}], "skus": [{"specIds": ["own-id"]}]}
    before = deepcopy(source)
    runner.service.repository.edit_snapshot.return_value = source
    claim = {"product_id": "12345678", "revision": 7, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    rule = {"items": [{"required": True, "additions": {"cp_id": 4704, "name": "尺码大小",
        "ui_type": "cascader_multi_select", "property_values": [
            {"cp_id": 4704, "cpv_id": 38314, "value": "均码", "is_leaf": True}]}}], "additions": {}}
    runner._process_worker(claim, "schema", "1000001535", "测试商品", None)
    terminal = SimpleNamespace(status="success", result={**success_result(), "sku_rules": rule})
    assert runner.accept_worker_delivery(delivery_context(), terminal, "a" * 64)
    result = runner.queue.complete.call_args.args[1]
    assert result["status"] == "ready" and result["skuCheck"]["status"] == "verified"
    assert result["skuCheck"]["dimensions"][0]["values"][0]["optionId"] == "38314"
    assert source == before
    shop = str(uuid5(NAMESPACE_URL, "ecommerce-worker:douyin:shop-1"))
    assert CategoryCache(settings.category_cache_file).get("douyin_sku_rule_v1", shop, "1000001535")["rule"] == rule


def test_stale_precheck_cannot_write_douyin_rule_cache(settings, tmp_path):
    from app.modules.category_lookup.cache import CategoryCache
    settings = settings.model_copy(update={"category_cache_file": tmp_path / "cache.sqlite3",
                                          "sku_rule_precheck_enabled": True})
    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"))
    runner.service.settings = settings
    runner.queue.claim_worker_result.return_value = ("stale", None)
    cache = CategoryCache(settings.category_cache_file)
    cache.reserve_douyin_sku("1000001535", "12345678", 7)
    terminal = SimpleNamespace(status="success", result={**success_result(), "sku_rules": {"items": [], "additions": {}}})
    assert runner.accept_worker_delivery(delivery_context(), terminal, "a" * 64) is False
    assert cache.fresh_douyin_sku_rules("1000001535") == []


def test_old_worker_result_never_uses_another_shops_rule(settings, tmp_path):
    from app.modules.category_lookup.cache import CategoryCache
    settings = settings.model_copy(update={"category_cache_file": tmp_path / "cache.sqlite3",
                                          "sku_rule_precheck_enabled": True})
    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"))
    runner.service.settings = settings
    runner.service.repository.edit_snapshot.return_value = {"sourceCategoryId": "1000001535", "category": [],
        "specGroups": [{"name": "尺码大小", "values": [{"id": "own", "name": "均码"}]}]}
    cache = CategoryCache(settings.category_cache_file)
    rule = {"items": [{"additions": {"cp_id": 4704, "name": "尺码大小", "ui_type": "cascader_multi_select",
        "property_values": [{"cp_id": 4704, "cpv_id": 38314, "value": "均码", "is_leaf": True}]}}], "additions": {}}
    cache.reserve_douyin_sku("1000001535", "other-product", 1)
    assert cache.put_douyin_sku("other-shop", "1000001535", "other-product", 1, rule)
    claim = {"product_id": "12345678", "revision": 7, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    assert runner.accept_worker_delivery(delivery_context(), SimpleNamespace(status="success", result=success_result()), "a" * 64)
    result = runner.queue.complete.call_args.args[1]
    assert result["status"] == "failed" and result["skuCheck"]["status"] == "unknown"
    assert any(item["code"] == "sku_rule_unknown" for item in result["issueDetails"])


@pytest.mark.parametrize(("status", "result", "expected"), [
    ("failed", {"error_stage": "platform", "platform_code": "10008"}, "平台预检失败（代码 10008）"),
    ("failed", {"error_stage": "session", "safe_error_code": "RPA_BRIDGE_UNAVAILABLE", "platform_code": None},
     "读取本机店铺会话未完成"),
    ("failed", {"error_stage": "session", "safe_error_code": "RPA_SESSION_UNAVAILABLE", "platform_code": None},
     "读取本机店铺会话未完成"),
    ("failed", {"error_stage": "session", "safe_error_code": "RPA_SHOP_IDENTITY_UNCONFIRMED", "platform_code": None},
     "读取本机店铺会话未完成"),
    ("failed", {"error_stage": "session", "safe_error_code": "UNRECOGNIZED_CODE", "platform_code": None},
     "读取本机店铺会话未完成"),
    ("failed", {"error_stage": "session", "platform_code": None}, "读取本机店铺会话未完成"),
    ("failed", {"error_stage": "platform", "platform_code": "<private>"}, "平台预检失败"),
])
def test_terminal_failure_is_visible_without_redispatch(settings, status, result, expected):
    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"))
    claim = {"product_id": "12345678", "revision": 2, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    identity = {key: value for key, value in success_result().items() if key != "items"}
    runner.accept_worker_delivery(delivery_context(2), SimpleNamespace(status=status, result={**identity, **result}), "a" * 64)
    runner.queue.defer_worker.assert_not_called()
    assert runner.queue.complete.call_args.args[1]["issues"] == [expected]


def test_only_supported_explicit_session_expiry_waits_for_another_shop(settings):
    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"))
    claim = {"product_id": "12345678", "revision": 2, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    runner.queue.defer_worker.return_value = True
    context = delivery_context(2)
    context.session_retry_supported = True
    identity = {key: value for key, value in success_result().items() if key != "items"}
    terminal = SimpleNamespace(status="failed", error_code="SHOP_SESSION_EXPIRED",
        result={**identity, "error_stage": "session", "safe_error_code": "SHOP_SESSION_EXPIRED"})
    assert runner.accept_worker_delivery(context, terminal, "a" * 64)
    runner.queue.defer_worker.assert_called_once_with(claim)
    runner.queue.complete.assert_not_called()


def test_legacy_worker_session_expiry_is_not_silently_redispatched(settings):
    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"))
    claim = {"product_id": "12345678", "revision": 2, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    identity = {key: value for key, value in success_result().items() if key != "items"}
    terminal = SimpleNamespace(status="failed", error_code="SHOP_SESSION_EXPIRED",
        result={**identity, "error_stage": "session", "safe_error_code": "SHOP_SESSION_EXPIRED"})
    assert runner.accept_worker_delivery(delivery_context(2), terminal, "a" * 64)
    runner.queue.defer_worker.assert_not_called()
    runner.queue.complete.assert_called_once()


def test_platform_retry_waits_for_ack_and_reuses_exact_receipt_after_restart(settings, tmp_path):
    from app.modules.prechecks.retry_store import PrecheckRetryStore

    next_task = uuid5(NAMESPACE_URL, "replacement")
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        current = TASK_ID if len(requests) == 1 else next_task
        return httpx.Response(202, json={"task_id": str(current), "status": "running"})
    runner = make_runner(settings, handler)
    runner.retry_store = PrecheckRetryStore(tmp_path / 'category.sqlite3')
    claim = {"product_id": "12345678", "revision": 2, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    runner.queue.defer_worker.return_value = True
    context = delivery_context(2)
    context.platform_retry_supported = True
    result = {**{key: value for key, value in success_result().items() if key != "items"},
              "error_stage": "platform", "safe_error_code": "PLATFORM_BUSINESS_REJECTED", "platform_code": 10004}
    body = {"status": "failed", "result": result, "error_code": "PLATFORM_BUSINESS_REJECTED", "error_message": "safe"}
    wire = json.dumps(body, ensure_ascii=False, indent=2).encode()
    terminal = SimpleNamespace(status="failed", result=result, error_code="PLATFORM_BUSINESS_REJECTED")
    assert runner.accept_worker_delivery(context, terminal, hashlib.sha256(wire).hexdigest(), body=wire)
    runner.queue.complete.assert_not_called()
    runner.retry_store = PrecheckRetryStore(tmp_path / 'category.sqlite3')
    receipt = runner.retry_store.latest(claim['product_id'], claim['revision'])
    runner.queue.reset_mock()
    runner._process_worker(claim, 'schema', '1000001535', '测试商品', None, retry_receipt=receipt)
    runner.queue.defer_worker.assert_called_once_with(claim)
    runner.queue.wait_for_worker.assert_not_called()
    assert requests[0]['retry'] == {"previous_task_id": str(TASK_ID), "terminal_json": wire.decode()}
    assert not runner.retry_store.latest(claim['product_id'], claim['revision']).dispatched
    runner.queue.reset_mock()
    runner._process_worker(claim, 'schema', '1000001535', '测试商品', None, retry_receipt=receipt)
    runner.queue.wait_for_worker.assert_called_once_with(claim)
    assert runner.retry_store.latest(claim['product_id'], claim['revision']).dispatched
    assert requests[1]['retry']['terminal_json'].encode() == wire


def test_exhausted_platform_retry_reports_last_real_failure(settings, tmp_path):
    from app.modules.prechecks.retry_store import PrecheckRetryStore
    runner = make_runner(settings, lambda request: httpx.Response(409, json={"code": "PRECHECK_PLATFORM_RETRY_EXHAUSTED"}))
    runner.retry_store = PrecheckRetryStore(tmp_path / 'category.sqlite3')
    claim = {"product_id": "12345678", "revision": 2, "attempts": 1}
    wire = json.dumps({"status": "failed", "result": {"error_stage": "platform", "platform_code": 10004}}).encode()
    runner.retry_store.put(claim['product_id'], claim['revision'], str(TASK_ID), hashlib.sha256(wire).hexdigest(), wire, 'platform')
    receipt = runner.retry_store.latest(claim['product_id'], claim['revision'])
    runner._process_worker(claim, 'schema', '1000001535', '测试商品', None, retry_receipt=receipt)
    assert runner.queue.complete.call_args.args[1]['issues'] == ["平台预检失败（代码 10004）"]
    assert runner.queue.complete.call_args.args[1]['_worker_receipt'] == {
        'task_id': str(TASK_ID), 'sha256': hashlib.sha256(wire).hexdigest()}
    assert runner.retry_store.latest(claim['product_id'], claim['revision']) is None


def test_pending_retry_is_bounded_across_runner_restarts(settings, tmp_path):
    from app.modules.prechecks.retry_store import PrecheckRetryStore

    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(202, json={"task_id": str(TASK_ID), "status": "failed"})

    runner = make_runner(settings, handler)
    cache = tmp_path / 'category.sqlite3'
    runner.retry_store = PrecheckRetryStore(cache)
    claim = {"product_id": "12345678", "revision": 2, "attempts": 1}
    wire = b'{"status":"failed","result":{"error_stage":"platform","platform_code":10004}}'
    runner.retry_store.put(claim['product_id'], claim['revision'], str(TASK_ID),
                           hashlib.sha256(wire).hexdigest(), wire, 'platform')
    for _ in range(12):
        # The counter and proof are read from disk again after every restart.
        runner.retry_store = PrecheckRetryStore(cache)
        receipt = runner.retry_store.latest(claim['product_id'], claim['revision'])
        runner._process_worker(claim, 'schema', '1000001535', '测试商品', None, retry_receipt=receipt)
    assert len(calls) == 12 and runner.queue.complete.call_count == 0
    receipt = PrecheckRetryStore(cache).latest(claim['product_id'], claim['revision'])
    runner._process_worker(claim, 'schema', '1000001535', '测试商品', None, retry_receipt=receipt)
    assert len(calls) == 12
    assert runner.queue.complete.call_args.args[1]['issues'] == ["平台预检失败（代码 10004）"]
    assert PrecheckRetryStore(cache).latest(claim['product_id'], claim['revision']) is None


def test_10004_without_negotiated_protocol_does_not_retry(settings, tmp_path):
    from app.modules.prechecks.retry_store import PrecheckRetryStore

    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"))
    runner.retry_store = PrecheckRetryStore(tmp_path / 'category.sqlite3')
    claim = {"product_id": "12345678", "revision": 2, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    result = {**{key: value for key, value in success_result().items() if key != "items"},
              "error_stage": "platform", "safe_error_code": "PLATFORM_BUSINESS_REJECTED", "platform_code": 10004}
    terminal = SimpleNamespace(status="failed", result=result, error_code="PLATFORM_BUSINESS_REJECTED")
    assert runner.accept_worker_delivery(delivery_context(2), terminal, "a" * 64, body=b'{}')
    assert runner.queue.complete.call_args.args[1]['issues'] == ["平台预检失败（代码 10004）"]
    assert runner.retry_store.latest(claim['product_id'], claim['revision']) is None


def test_expired_second_shop_preserves_last_failure_when_retry_is_exhausted(settings, tmp_path):
    from app.modules.prechecks.retry_store import PrecheckRetryStore

    second_task = uuid5(NAMESPACE_URL, 'second-shop')
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(202, json={'task_id': str(second_task), 'status': 'running'})
        return httpx.Response(409, json={'code': 'PRECHECK_PLATFORM_RETRY_EXHAUSTED'})
    runner = make_runner(settings, handler)
    runner.retry_store = PrecheckRetryStore(tmp_path / 'category.sqlite3')
    claim = {'product_id': '12345678', 'revision': 2, 'attempts': 1}
    previous = b'{"status":"failed","result":{"error_stage":"platform","platform_code":10004}}'
    runner.retry_store.put(claim['product_id'], claim['revision'], str(TASK_ID),
                           hashlib.sha256(previous).hexdigest(), previous, 'platform')
    runner.retry_store.mark_dispatched(runner.retry_store.latest(claim['product_id'], claim['revision']))
    context = delivery_context(2)
    context.task_id = second_task
    context.session_retry_supported = context.platform_retry_supported = True
    result = {**{key: value for key, value in success_result().items() if key != 'items'},
              'error_stage': 'session', 'safe_error_code': 'SHOP_SESSION_EXPIRED', 'platform_code': None}
    wire = json.dumps({'status': 'failed', 'result': result, 'error_code': 'SHOP_SESSION_EXPIRED'}).encode()
    terminal = SimpleNamespace(status='failed', result=result, error_code='SHOP_SESSION_EXPIRED')
    runner.queue.claim_worker_result.return_value = ('claimed', claim)
    runner.queue.defer_worker.return_value = True
    assert runner.accept_worker_delivery(context, terminal, hashlib.sha256(wire).hexdigest(), body=wire)
    receipt = runner.retry_store.latest(claim['product_id'], claim['revision'])
    assert receipt.kind == 'session' and not receipt.dispatched
    runner.queue.reset_mock()
    runner._process_worker(claim, 'schema', '1000001535', '测试商品', None, retry_receipt=receipt)
    runner.queue.defer_worker.assert_called_once_with(claim)
    assert 'retry' not in calls[0]
    runner._process_worker(claim, 'schema', '1000001535', '测试商品', None, retry_receipt=receipt)
    assert runner.queue.complete.call_args.args[1]['issues'] == ['读取本机店铺会话未完成']
    assert runner.retry_store.latest(claim['product_id'], claim['revision']) is None


def test_expired_session_outside_platform_retry_keeps_existing_wait_behavior(settings, tmp_path):
    from app.modules.prechecks.retry_store import PrecheckRetryStore

    runner = make_runner(settings, lambda request: pytest.fail('unexpected request'))
    runner.retry_store = PrecheckRetryStore(tmp_path / 'category.sqlite3')
    claim = {'product_id': '12345678', 'revision': 2, 'attempts': 1}
    runner.queue.claim_worker_result.return_value = ('claimed', claim)
    runner.queue.defer_worker.return_value = True
    context = delivery_context(2)
    context.session_retry_supported = context.platform_retry_supported = True
    result = {**{key: value for key, value in success_result().items() if key != 'items'},
              'error_stage': 'session', 'safe_error_code': 'SHOP_SESSION_EXPIRED'}
    wire = json.dumps({'status': 'failed', 'result': result, 'error_code': 'SHOP_SESSION_EXPIRED'}).encode()
    terminal = SimpleNamespace(status='failed', result=result, error_code='SHOP_SESSION_EXPIRED')
    assert runner.accept_worker_delivery(context, terminal, hashlib.sha256(wire).hexdigest(), body=wire)
    runner.queue.defer_worker.assert_called_once_with(claim)
    assert runner.retry_store.latest(claim['product_id'], claim['revision']) is None


def test_late_and_duplicate_results_do_not_repeat_product_processing(settings):
    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"))
    claim = {"product_id": "12345678", "revision": 1, "attempts": 1}
    runner.queue.claim_worker_result.side_effect = [("claimed", claim), ("duplicate", None), ("stale", None)]
    terminal = SimpleNamespace(status="success", result=success_result())
    assert runner.accept_worker_delivery(delivery_context(1), terminal, "a" * 64)
    assert runner.accept_worker_delivery(delivery_context(1), terminal, "a" * 64)
    assert not runner.accept_worker_delivery(delivery_context(1), terminal, "a" * 64)
    runner.queue.complete.assert_called_once()


def test_network_failure_is_deferred_but_auth_and_conflict_fail_closed(settings):
    claim = {"product_id": "12345678", "revision": 1, "attempts": 1}
    for http_status in (401, 409, 503):
        runner = make_runner(settings, lambda request: httpx.Response(http_status))
        runner.process(claim)
        if http_status == 503:
            runner.queue.defer_worker.assert_called_once_with(claim, unavailable=True)
            runner.queue.complete.assert_not_called()
        else:
            runner.queue.defer_worker.assert_not_called()
            assert runner.queue.complete.call_args.args[1]["status"] == "failed"
            assert runner.queue.complete.call_args.args[1]["issues"] == [
                "预检服务未授权" if http_status == 401 else "预检任务内容不一致，请重新预检"]


def test_result_stream_supports_large_schema_but_rejects_over_limit(settings):
    result = success_result([{"id": "large", "name": "x" * (1024 * 1024 + 10)}])
    def handler(request):
        return httpx.Response(200, json={"task_id": str(TASK_ID), "status": "success",
                                        "result": result, "error_code": None, "error_message": None})
    client = CentralApplicationClient(settings, transport=httpx.MockTransport(handler))
    assert len(client.read_worker_precheck(TASK_ID).result["items"][0]["name"]) > 1024 * 1024
    result["items"][0]["name"] = "x" * (4 * 1024 * 1024 + 20 * 1024)
    with pytest.raises(CentralConnectionError, match="invalid_response"):
        client.read_worker_precheck(TASK_ID)


def test_central_task_identity_mismatch_is_rejected(settings):
    client = CentralApplicationClient(settings, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"task_id": "8e55252f-5035-40b2-9673-d990a8f6e002",
                                                "status": "success", "result": success_result(),
                                                "error_code": None, "error_message": None})))
    with pytest.raises(CentralConnectionError, match="invalid_response"):
        client.read_worker_precheck(TASK_ID)


def test_missing_category_is_checked_locally_without_worker_or_platform(settings):
    local = detail()
    local["sourceCategoryId"] = None
    runner = make_runner(settings, lambda request: pytest.fail("unexpected central request"), local)
    claim = {"product_id": "12345678", "revision": 1, "attempts": 1}
    with patch("app.modules.prechecks.service.schema_auto", side_effect=AssertionError("unexpected platform request")):
        runner.process(claim)
    assert runner.queue.complete.call_args.args[1]["status"] == "needs_category"
    assert runner.queue.complete.call_args.args[1]["issues"] == ["类目未选择"]


def test_default_brand_still_advances_revision_and_new_result_is_correct(settings):
    item = {"id": "1687", "label": "品牌", "required": True,
            "additions": {"ui_type": "select", "diy_type": 0},
            "options": [{"value_id": "596120136", "value_name": "无品牌"}]}
    product = detail(edited=False)
    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"), product)
    repo = runner.service.repository
    repo.detail.side_effect = lambda _: deepcopy(product)
    def save_brand(*args, **kwargs):
        if product["sourceAttributes"]:
            return "unchanged"
        product["sourceAttributes"] = [{"id": "1687", "name": "品牌",
                                        "valueItems": [{"valueId": "596120136", "name": "无品牌"}]}]
        return "updated"
    repo.set_default_brand.side_effect = save_brand
    first = {"product_id": "12345678", "revision": 1, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", first)
    runner.accept_worker_delivery(delivery_context(1), SimpleNamespace(status="success", result=success_result([item])), "a" * 64)
    runner.queue.complete.assert_not_called()  # updating the package invalidated this claim
    assert repo.set_default_brand.call_args.kwargs["expected_precheck_claim"] == first
    second = {"product_id": "12345678", "revision": 2, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", second)
    runner.accept_worker_delivery(delivery_context(2), SimpleNamespace(status="success", result=success_result([item])), "b" * 64)
    assert runner.queue.complete.call_args.args[0]["revision"] == 2
    assert runner.queue.complete.call_args.args[1]["status"] == "ready"


def test_stale_claim_does_not_publish_worker_schema_or_result(settings):
    item = {"id": "1687", "label": "品牌", "required": True,
            "additions": {"ui_type": "select", "diy_type": 0},
            "options": [{"value_id": "596120136", "value_name": "无品牌"}]}
    runner = make_runner(settings, lambda request: pytest.fail("unexpected request"), detail(edited=False))
    runner.service.repository.set_default_brand.return_value = "stale"
    claim = {"product_id": "12345678", "revision": 1, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    with pytest.raises(RuntimeError, match="precheck changed"):
        runner.accept_worker_delivery(delivery_context(1), SimpleNamespace(status="success", result=success_result([item])), "a" * 64)
    runner.queue.complete.assert_not_called()
    runner.queue.defer_worker.assert_not_called()
    runner.queue.retry.assert_called_once_with(claim)


def test_missing_category_prediction_is_dispatched_and_returned_directly(settings):
    product = detail()
    product["sourceCategoryId"] = None
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(202, json={"task_id": str(TASK_ID), "status": "pending"})

    runner = make_runner(settings, handler, product)
    claim = {"product_id": "manual:12345678", "revision": 7, "attempts": 1}
    runner.process(claim)
    assert requests[0]["delivery"] == "product"
    assert requests[0]["input"]["operation"] == "predict"
    assert requests[0]["input"]["image_url"] == "https://example.invalid/main.jpg"
    runner.queue.wait_for_worker.assert_called_once_with(claim)
    context = delivery_context(7)
    context.product_id, context.category_id, context.operation = claim["product_id"], "0", "predict"
    result = {**{key: value for key, value in success_result().items() if key != "items"},
              "category_id": "0", "operation": "predict", "data": {"predict_cid": "1",
              "candidate_category_details": [{"first_cid": "1", "first_cname": "服饰",
                                               "deleted": False, "forbidden_status": 0}]}}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    with patch("app.modules.prechecks.service.predict_manual", side_effect=AssertionError("no second request")):
        assert runner.accept_worker_delivery(context, SimpleNamespace(status="success", result=result), "a" * 64)
    saved = runner.queue.complete.call_args.args[1]
    assert saved["status"] == "needs_category"
    assert saved["prediction"]["recommendedId"] == "1"


def test_pdd_selected_category_uses_the_same_worker_schema_path(settings):
    product = detail()
    product["product"]["source_platform"] = "pinduoduo"
    product["sourceCategoryId"] = None
    product["targetCategory"] = [{"id": "1000001535"}]
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(202, json={"task_id": str(TASK_ID), "status": "pending"})
    runner = make_runner(settings, handler, product)
    runner.process({"product_id": "pdd:12345678", "revision": 1, "attempts": 1})
    assert requests[0]["input"]["category_id"] == "1000001535"
    assert requests[0]["delivery"] == "product"


def test_jushuitan_source_category_never_becomes_douyin_schema_id(settings):
    product = detail()
    product["product"]["source_platform"] = "jushuitan"
    product["sourceCategoryId"] = "50003449"
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(202, json={"task_id": str(TASK_ID), "status": "pending"})
    runner = make_runner(settings, handler, product)
    runner.process({"product_id": "manual:12345678", "revision": 1, "attempts": 1})
    assert requests[0]["input"]["operation"] == "predict"
    assert requests[0]["input"]["category_id"] == "0"
    assert requests[0]["delivery"] == "product"
    product["targetCategory"] = [{"id": "1000001535", "name": "抖店类目"}]
    runner.process({"product_id": "manual:12345678", "revision": 2, "attempts": 1})
    assert requests[1]["input"].get("operation", "schema") == "schema"
    assert requests[1]["input"]["category_id"] == "1000001535"


def test_jushuitan_prediction_is_bound_to_saved_product_version(settings):
    product = detail()
    product["product"]["source_platform"] = "jushuitan"
    product["sourceCategoryId"] = "50003449"
    runner = make_runner(settings, lambda _: pytest.fail("must use returned worker result"), product)
    runner.service.repository.edit_snapshot.return_value = {"version": "b" * 64}
    claim = {"product_id": "manual:12345678", "revision": 7, "attempts": 1}
    runner.queue.claim_worker_result.return_value = ("claimed", claim)
    context = delivery_context(7)
    context.product_id, context.category_id, context.operation = claim["product_id"], "0", "predict"
    result = {**{key: value for key, value in success_result().items() if key != "items"},
              "category_id": "0", "operation": "predict", "data": {"predict_cid": "1",
              "candidate_category_details": [{"first_cid": "1", "first_cname": "居家日用",
                                               "deleted": False, "forbidden_status": 0}]}}
    with patch("app.modules.prechecks.service.predict_manual", side_effect=AssertionError("unexpected platform request")):
        assert runner.accept_worker_delivery(context, SimpleNamespace(status="success", result=result), "a" * 64)
    saved = runner.queue.complete.call_args.args[1]
    assert saved["status"] == "needs_category"
    assert saved["prediction"]["sourceVersion"] == "b" * 64


def test_pdd_without_target_category_uses_worker_prediction(settings):
    product = detail()
    product["product"]["source_platform"] = "pinduoduo"
    product["sourceCategoryId"] = None
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(202, json={"task_id": str(TASK_ID), "status": "pending"})
    runner = make_runner(settings, handler, product)
    runner.service.repository.export_rows.return_value = [{"source_platform": "pinduoduo", "uu_text": json.dumps({
        "product": {"title": "拼多多商品"}, "images": {"main": [{"url": "https://example.invalid/pdd.jpg"}]}})}]
    runner.process({"product_id": "pdd:12345678", "revision": 1, "attempts": 1})
    assert requests[0]["input"]["operation"] == "predict"
    assert requests[0]["input"]["title"] == "拼多多商品"
    assert requests[0]["input"]["image_url"] == "https://example.invalid/pdd.jpg"
