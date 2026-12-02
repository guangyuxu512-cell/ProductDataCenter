import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.modules.ai_workflow.reporting import (
    ReportingClient, ReportingOutbox, move_context, result_event, routing_event, work_event,
)
from app.modules.ai_workflow.store import WorkflowStore


def events(store):
    db = store._open(False)
    try:
        return [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM workflow_reporting_outbox ORDER BY sequence")]
    finally:
        db.close()


def make_work_event():
    product = {"product_id": "manual:123456789", "source_product_id": "1234567890123",
               "group_id": None, "group_name": None}
    state = {"leaseUntil": "2026-12-02T04:30:00+00:00"}
    return state, product, work_event(state, product, str(uuid4()), "working")


def test_event_schema_identity_sequence_and_sensitive_values():
    state, product, first = make_work_event()
    attempt = first["attemptId"]
    second = work_event(state, product, attempt, "working")
    finished = work_event(state, product, attempt, "completed")
    assert [item["detail"]["stateSequence"] for item in (first, second, finished)] == [1, 2, 3]
    assert len({item["eventId"] for item in (first, second, finished)}) == 3
    assert len({item["taskId"] for item in (first, second, finished)}) == 1
    assert first["detail"]["leaseUntil"] == state["leaseUntil"]
    assert first["group"] is None and first["actor"] is None
    assert datetime.fromisoformat(first["occurredAt"]).utcoffset() is not None
    result = result_event(state, product, attempt, "completed", routing=True)
    assert result["subject"] == {"type": "product", "id": product["product_id"], "externalId": "1234567890123"}
    assert result["detail"] == {"targetGroupId": None, "reasonCode": None, "routingState": "pending"}
    assert result["taskId"] == first["taskId"] and result["actor"] is None
    product.update(source_product_id="Bearer secret", group_id=str(uuid4()), group_name="Token=secret")
    redacted = result_event(state, product, attempt, "failed", routing=False)
    assert redacted["subject"]["externalId"] is None and redacted["group"]["name"] is None
    assert "secret" not in json.dumps(redacted)
    context = move_context(product, attempt, first["taskId"])
    target = str(uuid4())
    failed = routing_event(context, target, "failed", "group_changed")
    assert failed["detail"]["targetGroupId"] is None
    assert failed["detail"]["requestedTargetGroupId"] == target
    confirmed = routing_event(context, target, "completed")
    assert confirmed["detail"]["targetGroupId"] == target


def test_enqueue_commits_or_rolls_back_with_workflow_state(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite3", reporting_enabled=True)
    _, _, event = make_work_event()
    state = {"productId": "manual:123456789", "status": "running", "updatedAt": "2026-12-02T04:00:00+00:00"}
    with pytest.raises(RuntimeError):
        with store.transaction() as db:
            store.put_locked(db, state)
            store.enqueue_locked(db, event)
            raise RuntimeError("injected")
    assert store.read([state["productId"]]) == {}
    assert events(store) == []
    with store.transaction() as db:
        store.put_locked(db, state)
        store.enqueue_locked(db, event)
    assert events(store) == [event]


def test_disabled_reporting_does_not_create_outbox(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite3")
    _, _, event = make_work_event()
    with store.transaction() as db:
        store.enqueue_locked(db, event)
    db = store._open(False)
    try:
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE name='workflow_reporting_outbox'").fetchone()[0] == 0
    finally:
        db.close()


def test_invalid_optional_reporting_switch_does_not_stop_product_settings():
    settings = Settings(_env_file=None, reporting_enabled="not-a-boolean")
    assert settings.reporting_enabled is None


def test_timeout_after_receiver_commit_retries_identical_bytes_and_accepts_duplicate(tmp_path):
    token_path = tmp_path / "reporting-token"
    token_path.write_text("synthetic-reporting-credential", encoding="utf-8")
    store = WorkflowStore(tmp_path / "workflow.sqlite3", reporting_enabled=True)
    _, _, event = make_work_event()
    with store.transaction() as db:
        store.enqueue_locked(db, event)
    seen = []

    def receiver(request):
        seen.append(request.content)
        assert request.url.path == "/api/v1/reporting/events"
        assert request.headers["Authorization"] == "Bearer synthetic-reporting-credential"
        if len(seen) == 1:
            raise httpx.ReadTimeout("simulated lost response")
        return httpx.Response(200, json={"eventId": event["eventId"], "acceptedAt": "2026-12-02T04:00:00Z", "duplicate": True})

    client = ReportingClient(Settings(_env_file=None, reporting_base_url="https://reporting.invalid",
                                      reporting_token_file=token_path), transport=httpx.MockTransport(receiver))
    queue = ReportingOutbox(store)
    first = queue.reserve(0)
    accepted, error = client.send(first)
    assert accepted is None and error == "receiver_unavailable"
    assert queue.finish(first, error=error, current=0)
    assert queue.reserve(1) is None
    retry = queue.reserve(3)
    accepted, error = client.send(retry)
    assert accepted == "2026-12-02T04:00:00Z" and error is None
    assert queue.finish(retry, accepted_at=accepted, current=3)
    assert seen[0] == seen[1] == first["payload"].encode("utf-8")
    assert queue.reserve(1000) is None


def test_lease_recovery_and_concurrent_reservation_do_not_lose_events(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite3", reporting_enabled=True)
    with store.transaction() as db:
        for _ in range(100):
            _, _, event = make_work_event()
            store.enqueue_locked(db, event)
    queue = ReportingOutbox(store)
    with ThreadPoolExecutor(max_workers=12) as executor:
        reserved = list(executor.map(lambda _: queue.reserve(0), range(100)))
    assert len({item["eventId"] for item in reserved}) == 100
    assert queue.reserve(29) is None
    earliest = min(reserved, key=lambda item: item["sequence"])
    replay = queue.reserve(31)
    assert replay["eventId"] == earliest["eventId"]
    assert not queue.finish(earliest, accepted_at="2026-12-02T04:00:00Z", current=31)
    assert queue.finish(replay, accepted_at="2026-12-02T04:00:00Z", current=31)


@pytest.mark.parametrize("status,receipt", [
    (201, {"eventId": "wrong", "acceptedAt": "2026-12-02T04:00:00Z", "duplicate": False}),
    (200, {"eventId": "same", "acceptedAt": "2026-12-02T04:00:00Z", "duplicate": False}),
    (201, {"eventId": "same", "acceptedAt": "2026-12-02T04:00:00", "duplicate": False}),
    (409, {}),
])
def test_invalid_or_conflicting_receipt_is_never_acknowledged(tmp_path, status, receipt):
    token = tmp_path / "token"
    token.write_text("test-credential", encoding="utf-8")
    client = ReportingClient(Settings(_env_file=None, reporting_base_url="https://reporting.invalid",
                                      reporting_token_file=token),
                             transport=httpx.MockTransport(lambda request: httpx.Response(status, json=receipt)))
    accepted, error = client.send({"eventId": "same", "payload": "{}"})
    assert accepted is None
    assert error == ("conflict" if status == 409 else "invalid_receipt")


@pytest.mark.skipif(os.environ.get("PDC_RUN_REPORTING_STRESS") != "1", reason="explicit isolated stress run only")
def test_100k_state_and_outbox_backlog_recovers_and_deduplicates(tmp_path):
    started = time.perf_counter()
    path = tmp_path / "stress-workflow.sqlite3"
    store = WorkflowStore(path, reporting_enabled=True)
    count = 100_000
    group_id = str(uuid4())
    for offset in range(0, count, 1000):
        with store.transaction() as db:
            for number in range(offset, min(offset + 1000, count)):
                product_id = f"manual:{100_000_000 + number}"
                product = {"product_id": product_id, "source_product_id": None,
                           "group_id": group_id, "group_name": "隔离测试组"}
                state = {"productId": product_id, "status": "running", "updatedAt": "2026-12-02T04:00:00+00:00",
                         "leaseUntil": "2026-12-02T04:30:00+00:00"}
                store.enqueue_locked(db, work_event(state, product, str(uuid4()), "working"))
                store.put_locked(db, state)
    inserted_at = time.perf_counter()
    queue = ReportingOutbox(store)
    receiver = {}
    retries = 0
    for number in range(1000):
        entry = queue.reserve(10)
        assert entry is not None and entry["eventId"] not in receiver
        receiver[entry["eventId"]] = entry["payload"]
        if number % 10 == 0:
            # Receiver committed, but the response was lost.
            assert queue.finish(entry, error="receiver_unavailable", current=10)
            entry = queue.reserve(13)
            assert receiver[entry["eventId"]] == entry["payload"]
            retries += 1
        assert queue.finish(entry, accepted_at="2026-12-02T04:00:00Z", current=13)
    delivered_at = time.perf_counter()
    for offset in range(0, count, 10_000):
        ids = [f"manual:{100_000_000 + number}" for number in range(offset, offset + 200)]
        assert len(store.read(ids)) == 200
    restarted = ReportingOutbox(WorkflowStore(path, reporting_enabled=True))
    leased = restarted.reserve(20)
    assert restarted.reserve(49)["eventId"] != leased["eventId"]
    replay = restarted.reserve(51)
    assert replay["eventId"] == leased["eventId"] and replay["payload"] == leased["payload"]
    db = store._open(False)
    try:
        assert db.execute("SELECT count(*) FROM workflow_state").fetchone()[0] == count
        assert db.execute("SELECT count(*) FROM workflow_reporting_outbox WHERE status='sent'").fetchone()[0] == 1000
        assert db.execute("SELECT count(*) FROM workflow_reporting_outbox WHERE status='pending'").fetchone()[0] == count - 1000
        plan = " ".join(str(row) for row in db.execute(
            "EXPLAIN QUERY PLAN SELECT sequence FROM workflow_reporting_outbox INDEXED BY workflow_reporting_order "
            "WHERE status='pending' AND available_at<=0 ORDER BY sequence LIMIT 1"))
        assert "workflow_reporting_order" in plan and "TEMP B-TREE" not in plan
    finally:
        db.close()
    print(f"REPORTING_STRESS state={count} outbox={count} unique_delivered=1000 duplicate_retries={retries} "
          f"query_ids=2000 insert_seconds={inserted_at-started:.2f} "
          f"delivery_seconds={delivered_at-inserted_at:.2f} total_seconds={time.perf_counter()-started:.2f} "
          f"sqlite_mib={path.stat().st_size / 1048576:.1f}")
