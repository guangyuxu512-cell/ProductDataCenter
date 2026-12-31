from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security.access import require_api_access
from app.core.security.scoped_tokens import Principal
from app.main import create_application
from app.modules.listing_closure.consumer import ClosureConsumer
from app.modules.listing_closure.schemas import Batch, Retry, Rules
from app.modules.listing_closure.service import ClosureService
from app.modules.listing_closure.store import ClosureError, ClosureStore

BASE = "https://library.example"
VERSION = "a" * 64
PRODUCT = "manual:12345678"


def plan(store, shops=("11", "12", "13"), group=None, version=VERSION, product=PRODUCT):
    group = group or str(uuid4())
    batch = Batch.model_validate({"batchId": str(uuid4()), "saleType": 0, "products": [{"productId": product,
        "groupId": group, "productVersion": version, "shopIds": list(shops)}]})
    with store.transaction() as db:
        store.register_locked(db, batch, None, BASE)
    rows = store.batch(str(batch.batchId))["attempts"]
    return batch, {row["shop_id"]: row for row in rows}


def event(batch, row, cursor, outcome, *, revision=1, version=VERSION, submission="not_submitted", reason=None):
    platform = None
    if outcome == "published":
        revision, submission = 3, "submitted"
        platform = {"platformShopId": "101", "platformProductId": "3800000000000000001", "platformState": "online",
                    "confirmedAt": "2026-12-03T01:02:00Z", "evidenceRef": "confirmed.1"}
    identity = json.dumps(["a" * 32, row["shop_id"], row["product_id"], revision], ensure_ascii=False, separators=(",", ":"))
    return {"eventId": hashlib.sha256(identity.encode()).hexdigest(),
            "cursor": str(cursor), "schemaVersion": 1, "batchId": str(batch.batchId), "taskId": "a" * 32,
            "receiptId": None, "attemptId": row["attempt_id"], "attempt": row["attempt_no"], "workerId": "b" * 32,
            "libraryBase": BASE, "groupId": row["group_id"], "productId": row["product_id"],
            "expectedProductVersion": row["version"], "productVersion": version, "jstShopId": row["shop_id"],
            "saleType": 0, "outcome": outcome, "submissionState": submission, "revision": revision,
            "reasonCode": reason, "observedAt": "2026-12-03T01:02:00Z", "platform": platform}


def accept(store, records, after="0", *, source="reader"):
    return store.accept_page(source, BASE, after, {"items": records, "nextCursor": records[-1]["cursor"] if records else after,
                                                   "hasMore": False})


def current(store, batch, shop):
    return [r for r in store.batch(str(batch.batchId))["attempts"] if r["shop_id"] == shop][-1]


def test_three_shops_require_independent_evidence_and_await_unknown(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store)
    passed = event(batch, rows["11"], 1, "published")
    failure = event(batch, rows["12"], 2, "attribute_failed", reason="missing_attribute")
    unknown = event(batch, rows["13"], 3, "pending", submission="unknown", version=None)
    accept(store, [passed, failure, unknown])
    completed, repair = str(uuid4()), str(uuid4())
    store.save_rules(Rules(enabled=True, publishedGroupId=completed, attributeFailedGroupId=repair))
    service = ClosureService(None, store)
    service.schedule_moves()
    assert store.batch(str(batch.batchId))["moves"] == []
    accept(store, [event(batch, rows["13"], 4, "published")], "3")
    service.schedule_moves()
    move = store.batch(str(batch.batchId))["moves"][0]
    assert (move["kind"], move["target_group"], move["status"]) == ("attribute_failed", repair, "pending")


def test_only_explicit_failures_can_be_retried_and_old_attempt_remains(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store)
    accept(store, [event(batch, rows["11"], 1, "published"),
        event(batch, rows["12"], 2, "not_submitted", reason="preparation_not_started"),
        event(batch, rows["13"], 3, "not_submitted", reason="cancelled_before_claim")])
    def retry(shop):
        return Retry.model_validate({"batchId": str(batch.batchId), "productId": PRODUCT, "shopId": shop,
            "previousAttemptId": rows[shop]["attempt_id"], "attemptId": str(uuid4()),
            "groupId": rows[shop]["group_id"], "productVersion": "b" * 64})
    for shop in ("11", "13"):
        with pytest.raises(ClosureError):
            with store.transaction() as db:
                store.retry_locked(db, retry(shop))
    request = retry("12")
    with store.transaction() as db:
        store.retry_locked(db, request)
    with store.transaction() as db:  # Same request cannot create a third attempt.
        store.retry_locked(db, request)
    assert current(store, batch, "12")["attempt_id"] == str(request.attemptId)
    assert current(store, batch, "11")["outcome"] == "published"
    old_late = event(batch, rows["12"], 4, "pending", revision=2, version=None, submission="unknown")
    accept(store, [old_late], "3")
    assert current(store, batch, "12")["outcome"] == "waiting"
    assert len([r for r in store.batch(str(batch.batchId))["attempts"] if r["shop_id"] == "12"]) == 2


def test_page_is_atomic_idempotent_and_recovered_after_restart(tmp_path):
    path = tmp_path / "closure.db"
    store = ClosureStore(path)
    batch, rows = plan(store, ("11", "12"))
    a, b = event(batch, rows["11"], 1, "published"), event(batch, rows["12"], 2, "pending", version=None, submission="unknown")
    bad = {**b, "libraryBase": "https://other.example"}
    with pytest.raises(ClosureError):
        accept(store, [a, bad])
    assert store.cursor("reader") == "0" and current(store, batch, "11")["outcome"] == "waiting"
    accept(store, [a, b])
    reopened = ClosureStore(path)
    assert reopened.cursor("reader") == "2" and current(reopened, batch, "11")["outcome"] == "published"
    accept(reopened, [a, b], source="rotated")
    assert current(reopened, batch, "11")["outcome"] == "published"
    conflict = {**a, "cursor": "3", "reasonCode": "different"}
    with pytest.raises(ClosureError):
        accept(reopened, [conflict], "2")
    assert reopened.cursor("reader") == "2"


def test_invalid_evidence_and_cross_library_are_never_accepted(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11",))
    fake = event(batch, rows["11"], 1, "published")
    fake["platform"]["platformState"] = "draft"
    with pytest.raises(ClosureError):
        accept(store, [fake])
    wrong = event(batch, rows["11"], 1, "published")
    wrong["libraryBase"] = "https://other.example"
    with pytest.raises(ClosureError):
        accept(store, [wrong])
    assert store.cursor("reader") == "0" and current(store, batch, "11")["outcome"] == "waiting"


def test_other_library_cannot_apply_same_product_and_attempt_ids(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11",))
    record = event(batch, rows["11"], 1, "published")
    record["libraryBase"] = "https://other.example"
    store.accept_page("other-reader", "https://other.example", "0", {"items": [record], "nextCursor": "1", "hasMore": False})
    assert current(store, batch, "11")["outcome"] == "waiting"
    assert store.health()["invalidReceipts"] == 1
    store.set_health("ok")
    assert store.health()["status"] == "ok"


def test_registration_is_serialized_and_does_not_create_duplicate_targets(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch = Batch.model_validate({"batchId": str(uuid4()), "saleType": 0, "products": [{"productId": PRODUCT,
        "groupId": str(uuid4()), "productVersion": VERSION, "shopIds": ["11", "12"]}]})
    def register(_):
        with store.transaction() as db:
            store.register_locked(db, batch, None, BASE)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(register, range(8)))
    assert len(store.batch(str(batch.batchId))["attempts"]) == 2
    duplicate = batch.model_copy(update={"batchId": uuid4()})
    with pytest.raises(ClosureError):
        with store.transaction() as db:
            store.register_locked(db, duplicate, None, BASE)


@pytest.mark.parametrize("reason", ["cancelled_before_claim", "stopped_before_submit"])
def test_explicit_new_batch_after_confirmed_cancellation_only(tmp_path, reason):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11",))
    accept(store, [event(batch, rows["11"], 1, "not_submitted", reason=reason)])
    replacement = batch.model_copy(update={"batchId": uuid4()})
    with store.transaction() as db:
        store.register_locked(db, replacement, None, BASE)
    assert len(store.batch(str(replacement.batchId))["attempts"]) == 1


@pytest.mark.parametrize("outcome,submission,reason", [
    ("published", "submitted", None), ("pending", "unknown", "lease_expired"),
    ("draft_saved", "submitted", None), ("warehouse_saved", "submitted", None),
    ("not_submitted", "not_submitted", "preparation_not_started"),
    ("failed", "not_submitted", "other_error"),
])
def test_new_batch_cannot_bypass_existing_success_or_retry(tmp_path, outcome, submission, reason):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11",))
    accept(store, [event(batch, rows["11"], 1, outcome, submission=submission, reason=reason)])
    replacement = batch.model_copy(update={"batchId": uuid4()})
    with pytest.raises(ClosureError):
        with store.transaction() as db:
            store.register_locked(db, replacement, None, BASE)


def test_orphan_receipts_do_not_starve_later_registered_attempt(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch = Batch.model_validate({"batchId": str(uuid4()), "saleType": 0, "products": [{"productId": PRODUCT,
        "groupId": str(uuid4()), "productVersion": VERSION, "shopIds": ["11"]}]})
    def orphan(index, *, product=None, attempt=None):
        row = {"attempt_id": attempt or str(uuid4()), "attempt_no": 1, "group_id": str(batch.products[0].groupId),
               "product_id": product or f"manual:{10000000 + index}", "version": VERSION, "shop_id": "11"}
        return event(batch, row, index + 1, "published")
    rows = [orphan(i) for i in range(205)]
    chosen = str(uuid4())
    last = orphan(205, product=PRODUCT, attempt=chosen)
    accept(store, rows[:200])
    accept(store, rows[200:] + [last], "200")
    with store.transaction() as db:
        store.register_locked(db, batch, None, BASE)
        db.execute("UPDATE closure_attempts SET attempt_id=? WHERE batch_id=?", (chosen, str(batch.batchId)))
    store.replay_unmatched()
    assert current(store, batch, "11")["outcome"] == "published"
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM closure_events WHERE applied=0").fetchone()[0] == 205


def test_dirty_queue_ignores_large_completed_history_and_idle_poll(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11",))
    with store.transaction() as db:
        db.executemany("INSERT INTO closure_events VALUES(?,?,?,?,?,?,?)", [
            ("old", f"{i:064x}", "0" * 64, i, "{}", 1, str(uuid4())) for i in range(20000)])
    service = ClosureService(None, store)
    store.save_rules(Rules(enabled=True, publishedGroupId=uuid4(), attributeFailedGroupId=uuid4()))
    service.schedule_moves()  # Historical events alone never schedule a move.
    assert store.batch(str(batch.batchId))["moves"] == []
    accept(store, [event(batch, rows["11"], 1, "published")])
    service.schedule_moves()
    assert store.batch(str(batch.batchId))["moves"][0]["kind"] == "published"
    service.schedule_moves()
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM closure_dirty_products").fetchone()[0] == 0


def test_consumer_uses_scoped_https_and_secret_never_enters_state(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11",))
    record = event(batch, rows["11"], 1, "published")
    calls = []
    def handler(request):
        calls.append((request.url.path, request.url.params["libraryBase"]))
        return httpx.Response(200, json={"items": [record], "nextCursor": "1", "hasMore": False})
    token_path = tmp_path / "reader"
    token_path.write_text("test-reader-secret", encoding="utf-8")
    settings = Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
        listing_closure_library_base_url=BASE, listing_closure_reader_token_file=token_path)
    consumer = ClosureConsumer(ClosureService(None, store), settings, transport=httpx.MockTransport(handler))
    assert consumer.poll_once() == (1, False)
    consumer.client.close()
    assert calls == [("/listing-api/v1/closure/receipts", BASE)]
    assert b"test-reader-secret" not in (tmp_path / "closure.db").read_bytes()


def test_read_only_token_cannot_manage_rules():
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("read", frozenset({"product.read"}))
    with TestClient(app) as client:
        assert client.get("/api/v1/listing-closure/rules").status_code == 403


def test_sku_identity_only_follows_verified_trace_and_survives_restart(tmp_path):
    from app.modules.listing_closure.identities import lookup
    store = ClosureStore(tmp_path / "proof.db")
    batch, rows = plan(store, ("11", "12"))
    receipt = dict(event(batch, rows["11"], 1, "published"), receiptId="c" * 64)
    other = event(batch, rows["12"], 2, "pending", submission="unknown")
    row = {k: receipt[k] for k in ("workerId", "receiptId", "libraryBase", "productId", "productVersion",
                                    "jstShopId", "groupId", "saleType", "outcome", "platform")}
    row.update(listingTaskId=receipt["taskId"], vendorProductId=receipt["platform"]["platformProductId"],
               submittedAt="2026-12-03T01:00:00Z", status="vendor_success", traceState="partial", skuLinks=[], skuCount=1)
    calls = []

    def handler(req):
        assert req.method == "GET"
        calls.append(req.url.path)
        if req.url.path.endswith("/closure/receipts"):
            return httpx.Response(200, json={"items": [receipt, other], "nextCursor": "2", "hasMore": False})
        assert req.url.params["receiptId"] == receipt["receiptId"]
        return httpx.Response(200, json={"items": [row], "next": None})

    reader = tmp_path / "reader"
    reader.write_text("test-only", encoding="utf-8")
    settings = Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
                        listing_closure_library_base_url=BASE, listing_closure_reader_token_file=reader)
    consumer = ClosureConsumer(ClosureService(None, store, BASE), settings, transport=httpx.MockTransport(handler))
    assert consumer.poll_once() == (2, False)
    assert not consumer.sync_identity()
    partial, = lookup(store, BASE, [PRODUCT])
    assert not partial["skuVerified"] and partial["shopId"] == "11"
    assert not lookup(store, "https://other.example", [PRODUCT])
    assert not lookup(store, BASE, [])
    row.update(traceState="verified", skuLinks=[{"librarySkuId": "S1", "specIds": ["1", "2"],
               "platformSkuId": "18888888888888888888", "evidenceRef": "trace.1"}])
    for field, value in (("workerId", "e"*32), ("jstShopId", "12"), ("productVersion", "b"*64), ("skuCount", 2)):
        assert not consumer.sync_identity()  # end of scan
        old, row[field] = row[field], value
        with pytest.raises(ClosureError):
            consumer.sync_identity()
        row[field] = old
    assert not consumer.sync_identity()
    assert consumer.sync_identity()
    assert not consumer.sync_identity()
    assert not consumer.sync_identity()
    consumer.client.close()
    saved, = lookup(ClosureStore(store.path), BASE, [PRODUCT])
    assert saved["skuVerified"] and saved["skuLinks"] == row["skuLinks"]
    assert current(store, batch, "12")["outcome"] == "pending"
    assert not store.batch(str(batch.batchId))["moves"]
    assert len(calls) == 7


def test_shadow_readback_lost_ack_and_unmatched_do_not_touch_moves(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11", "12"))
    pending = event(batch, rows["11"], 1, "pending", submission="unknown")
    orphan = dict(event(batch, rows["12"], 2, "published"), attemptId=str(uuid4()))
    reader = tmp_path / "consumer"
    reader.write_text("only-in-tests", encoding="utf-8")
    settings = Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
        listing_closure_library_base_url=BASE, listing_closure_reader_token_file=reader, listing_ledger_enabled=True,
        listing_ledger_base_url="https://ops.example", listing_ledger_token_file=reader)
    task = {"taskId": str(uuid4()), "state": "pending", "sequence": 1}
    writes = []

    def handler(req):
        assert req.url.host == "ops.example"
        if req.method == "GET":
            return httpx.Response(200, json={"items":[task]})
        data = json.loads(req.content)
        if req.url.path.endswith("/register"):
            assert data["shopId"] == "11" and data["goal"] == "published"
            task.update(data)
        else:
            assert req.url.path.endswith("/events")
            task.update(data)
            task["reason"] = data.get("reason")
            writes.append(data["state"])
            if len(writes) == 1:
                raise httpx.ReadTimeout("lost ack")
        return httpx.Response(200, json={"taskId":task["taskId"]})

    def make():
        return ClosureConsumer(ClosureService(None, store, BASE), settings, transport=httpx.MockTransport(handler))

    first = make()
    authority = first._connection()[-1]
    accept(store, [pending, orphan], source=authority)
    with pytest.raises(httpx.ReadTimeout):
        first.shadow.once()
    first.client.close()
    second = make()
    from types import SimpleNamespace
    logged = []
    second.log_agent = SimpleNamespace(record=lambda *args, **values: logged.append((args, values)))
    assert second.shadow.once() and not second.shadow.once()
    assert writes == ["review"]
    done = dict(event(batch, rows["11"], 3, "published"), receiptId="c"*64)
    accept(store, [done], "2", source=authority)
    assert second.shadow.once() and not second.shadow.once()
    assert writes == ["review", "completed"]
    assert [x[0] for x in logged] == [("operation", "ledger.mirror", "warning"), ("operation", "ledger.mirror", "info")]
    assert all(x["shop_id"] == "11" and x["ledger_task_id"] == task["taskId"] and
               x["task_id"] == pending["taskId"] and str(x["attempt_id"]) == str(pending["attemptId"])
               for _, x in logged)
    assert current(store, batch, "12")["outcome"] == "waiting"
    assert not store.batch(str(batch.batchId))["moves"]
    second.client.close()



def test_pending_by_shop_lost_registration_ack_then_receipt_after_restart(tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11", "12"))
    reader = tmp_path / "consumer"
    reader.write_text("test-only", encoding="utf-8")
    settings = Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
        listing_closure_library_base_url=BASE, listing_closure_reader_token_file=reader,
        listing_ledger_enabled=True, listing_ledger_start_at=1,
        listing_ledger_base_url="https://ops.example", listing_ledger_token_file=reader)
    registrations, tasks, writes = {}, {}, []
    def handler(req):
        assert req.url.host == "ops.example"
        if req.method == "GET":
            return httpx.Response(200, json={"items":[tasks[req.url.params["taskId"]]]})
        data = json.loads(req.content)
        if req.url.path.endswith("/register"):
            key = data["eventId"]
            if key not in registrations:
                registrations[key] = data
                task_id = str(uuid4())
                tasks[task_id] = dict(data, taskId=task_id, state="pending", sequence=1)
                if len(registrations) == 1:
                    raise httpx.ReadTimeout("lost registration")
            assert registrations[key] == data
            return httpx.Response(200, json=next(t for t in tasks.values() if t["attemptId"]==data["attemptId"]))
        assert req.url.path.endswith("/events")
        writes.append(data)
        tasks[data["taskId"]].update(data)
        return httpx.Response(200, json={})

    def make():
        return ClosureConsumer(ClosureService(None, store, BASE), settings, transport=httpx.MockTransport(handler))

    first = make()
    authority = first._connection()[-1]
    with pytest.raises(httpx.ReadTimeout):
        first.shadow.once()
    first.client.close()
    passed = dict(event(batch, rows["11"], 1, "published"), receiptId="c"*64,
                  observedAt=datetime.now(timezone.utc).isoformat())
    passed["platform"]["confirmedAt"] = passed["observedAt"]
    accept(store, [passed], source=authority)
    second = make()
    second.log_agent = SimpleNamespace(record=lambda *args, **kwargs:False)
    with pytest.raises(ClosureError,match="日志"):
        second.shadow.once()
    assert second.shadow.once()  # The second shop is independent.
    assert len(writes)==1
    second.client.close()
    third = make()
    assert third.shadow.once() and not third.shadow.once()
    assert len(tasks)==2 and len(writes)==1
    assert {t["shopId"]:t["state"] for t in tasks.values()} == {"11":"completed","12":"pending"}
    assert {t["attemptId"] for t in tasks.values()} == {v["attempt_id"] for v in rows.values()}
    assert not store.batch(str(batch.batchId))["moves"]
    third.client.close()


def test_pre_registration_excludes_history_and_orphans(tmp_path):
    store = ClosureStore(tmp_path / "closure.db")
    batch, rows = plan(store, ("11",))
    reader = tmp_path / "consumer"
    reader.write_text("test-only", encoding="utf-8")
    settings = Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
        listing_closure_library_base_url=BASE, listing_closure_reader_token_file=reader,
        listing_ledger_enabled=True, listing_ledger_start_at=4102444800,
        listing_ledger_base_url="https://ops.example", listing_ledger_token_file=reader)
    def reject(_):
        pytest.fail("no request for old plans or unregistered receipts")
    consumer=ClosureConsumer(ClosureService(None, store, BASE), settings, transport=httpx.MockTransport(reject))
    orphan = dict(event(batch, rows["11"], 1, "published"), attemptId=str(uuid4()))
    accept(store, [orphan], source=consumer._connection()[-1])
    assert not consumer.shadow.once()
    assert current(store, batch, "11")["outcome"] == "waiting"
    consumer.client.close()


def test_direct_excludes_old_submissions_and_conflicting_shops(tmp_path):
    from datetime import datetime
    from app.modules.listing_closure.shadow import ListingShadow
    batch, rows = plan(ClosureStore(tmp_path / "source.db"), ("11",))
    store = ClosureStore(tmp_path / "history.db")
    reader = tmp_path / "consumer"
    reader.write_text("test-only", encoding="utf-8")
    settings = Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
        listing_closure_library_base_url=BASE, listing_closure_reader_token_file=reader,
        listing_ledger_enabled=True, listing_ledger_start_at=int(datetime.fromisoformat("2026-12-03T01:00:00+00:00").timestamp()),
        listing_ledger_base_url="https://ops.example", listing_ledger_token_file=reader)
    r = dict(event(batch, rows["11"], 701, "published"), receiptId="c"*64)
    trace = dict(source="remote", receiptId=r["receiptId"], workerId=r["workerId"], listingTaskId=r["taskId"],
        libraryBase=BASE, jstShopId="11", productId=PRODUCT, groupId=r["groupId"], productVersion=VERSION, saleType=0,
        status="vendor_success", platform=r["platform"], outcome="published", observedAt=r["observedAt"],
        submittedAt="2026-12-02T11:02:00Z")
    calls = []

    def handler(req):
        assert req.method == "GET" and req.url.host == "relay.example"
        calls.append(req.url.path)
        return httpx.Response(200, json={"items": [trace]})

    c = ClosureConsumer(ClosureService(None, store, BASE), settings, transport=httpx.MockTransport(handler))
    gen = c.shadow._generation()
    accept(store, [r], source=c._connection()[-1])
    assert gen != c.shadow._generation()
    assert not c.shadow.once()
    settings.listing_ledger_relay_after = 701
    assert not c.shadow.once() and calls == []
    settings.listing_ledger_relay_after = 700
    with pytest.raises(ClosureError):
        c.shadow.once()
    trace.update(submittedAt=r["observedAt"], jstShopId="22")
    with pytest.raises(ClosureError):
        ListingShadow(c).once()
    assert len(calls) == 2
    with store.transaction() as db:
        assert not db.execute("SELECT 1 FROM closure_cursors WHERE source LIKE 'ledger:%'").fetchone()
        assert db.execute("SELECT applied FROM closure_events").fetchone()[0] == 0
    c.client.close()


def test_idle_observer_checks_high_water_marks_and_retries_after_errors():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.modules.listing_closure.shadow import ListingShadow

    stop = Mock()
    stop.is_set.side_effect = [False] * 5 + [True]
    observer = ListingShadow(SimpleNamespace(service=SimpleNamespace(store=None), stop_event=stop))
    observer._generation = Mock(side_effect=[(0, 0)] * 4 + [(1, 0)])
    observer.once = Mock(side_effect=[ClosureError(503, "retry"), False, False, True])
    observer.run()
    assert observer.once.call_count == 4


def test_shop_filter_precedes_latest_batch_and_category_mode_never_routes(tmp_path):
    store = ClosureStore(tmp_path / "scope.sqlite")
    first, _ = plan(store, ("11", "12"))
    second, _ = plan(store, ("13",))
    assert store.latest_products([PRODUCT])[0]["batchId"] == str(second.batchId)
    row, = store.latest_products([PRODUCT], "11", BASE)
    assert row["batchId"] == str(first.batchId)
    assert [s["shopId"] for s in row["shops"]] == ["11"]
    assert store.latest_products([PRODUCT], "11", "https://other.example") == []
    assert store.latest_products([PRODUCT], "14", BASE) == []
    assert not ClosureService(None, store, BASE, categories_only=True).schedule_moves()


def test_shop_history_merges_local_pending_and_remote_legacy_within_scope(tmp_path, monkeypatch):
    store = ClosureStore(tmp_path / "local.sqlite")
    plan(store, ("11",))
    reader = tmp_path / "consumer"
    reader.write_text("test-only", encoding="utf-8")
    settings = Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
                        listing_closure_library_base_url=BASE, listing_closure_reader_token_file=reader)
    service = ClosureService(None, store, BASE, categories_only=True)
    window, old, hidden, moved = uuid4().hex, "manual:12345679", "manual:12345680", "manual:12345681"
    principal = Principal(uuid4().hex, frozenset(["listing.read","product.read"]), frozenset([str(uuid4())]))
    visible = [PRODUCT, old, moved]
    monkeypatch.setattr(service, "_visible", lambda ids, principal: visible)
    data = dict(shopId="11", items=[dict(productId=PRODUCT,state="no_record"),
                                   dict(productId=old,state="draft_saved"),dict(productId=moved,state="failed")])
    def handler(req):
        assert req.method == "POST" and req.url.path == "/listing-api/v1/trace/shop-history"
        assert json.loads(req.content) == dict(libraryBase=BASE, windowId=window, shopId="11", productIds=[PRODUCT,old,moved])
        visible.remove(moved)
        return httpx.Response(200, json=data)
    consumer = ClosureConsumer(service, settings, transport=httpx.MockTransport(handler))
    with consumer.client:
        rows = service.shop_history(consumer,[PRODUCT,old,hidden,moved],principal,window,"11")
        assert [(r["productId"],r["state"]) for r in rows] == [(PRODUCT,"uncertain"),(old,"draft_saved")]
        for invalid in (dict(shopId="12"), dict(items=[]), dict(items=[{"state":[],"productId":pid}
                                                                        for pid in [PRODUCT,old,moved]])):
            visible.append(moved)
            data.update(invalid)
            with pytest.raises(ClosureError) as err:
                service.shop_history(consumer,[PRODUCT,old,hidden,moved],principal,window,"11")
            assert err.value.status == 502
            data["shopId"] = "11"

def test_history_http_rejects_missing_window_access_before_calling_relay(monkeypatch):
    from types import SimpleNamespace
    from app.modules.listing_closure import api
    from fastapi import HTTPException
    app = create_application()
    window = uuid4().hex
    route = "/api/v1/listing-closure/shop-history?windowId=" + window + "&shopId=11"
    principal = Principal(uuid4().hex, frozenset({"listing.read","product.read"}))
    app.dependency_overrides[require_api_access] = lambda: principal
    history = [{"productId": PRODUCT, "state": "draft_saved"}]
    calls = []
    def lookup(consumer, ids, actor, requested, shop):
        calls.append((actor.token_id, requested, shop, ids))
        return history
    allowed = False
    def verify(raw, actor, requested):
        assert actor == principal and requested == window
        if not allowed:
            raise HTTPException(403)
    monkeypatch.setattr(api,"require_listing_window",verify)
    with TestClient(app) as client:
        app.state.listing_consumer = SimpleNamespace(service=SimpleNamespace(shop_history=lookup))
        body = {"productIds":[PRODUCT]}
        assert client.post(route,json=body).status_code == 403
        auth = {"Authorization":"Bearer syai_" + "a"*43}
        assert client.post(route,json=body,headers=auth).status_code == 403
        assert calls == []
        allowed = True
        response = client.post(route,json=body,headers=auth)
        assert response.status_code == 200 and response.json() == dict(shopId="11", items=history)
        assert calls == [(principal.token_id, window, "11", [PRODUCT])]
