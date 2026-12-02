import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security.access import require_api_access
from app.core.security.scoped_tokens import Principal
from app.main import create_application
from app.modules.ai_workflow.group_status import GroupStatusService
from app.modules.ai_workflow.reporting import ReportingOutbox, work_event
from app.modules.ai_workflow.service import WorkflowError
from app.modules.ai_workflow.store import WorkflowStore, WorkflowStoreUnavailable


class _GroupResult:
    def __init__(self, exists=True):
        self.exists = exists

    def first(self):
        return ("测试组",) if self.exists else None


class _GroupEngine:
    def __init__(self, exists=True):
        self.exists = exists

    def begin(self):
        return nullcontext(self)

    def execute(self, statement, params):
        assert "FROM product_groups" in str(statement)
        return _GroupResult(self.exists)


def _service(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite3", reporting_enabled=True)
    return GroupStatusService(_GroupEngine(), store), store


def _accept(service, group, actor="muse-instance-1", event=None, status="working", ttl=120, principal=None):
    return service.accept(event_id=event or str(uuid4()), group_id=group, actor_id=actor, actor_name=None,
                          status=status, ttl_seconds=ttl,
                          principal=principal or Principal("scope", frozenset({"group.read", "ai.group_status.write"})))


def _events(store):
    with store.transaction() as db:
        return [json.loads(row[0]) for row in db.execute("SELECT payload FROM workflow_reporting_outbox ORDER BY sequence")]


def test_group_status_is_durable_idempotent_and_explicit(tmp_path):
    service, store = _service(tmp_path)
    group, event_id = str(uuid4()), str(uuid4())
    first = _accept(service, group, event=event_id)
    assert _accept(service, group, event=event_id) == first
    assert first["stateSequence"] == 1
    assert (datetime.fromisoformat(first["leaseUntil"]) - datetime.fromisoformat(first["occurredAt"])).total_seconds() == 120
    event = _events(store)[0]
    assert event["eventType"] == "group.status" and event["eventId"] == event_id
    assert event["subject"] == {"type": "group", "id": group}
    assert event["group"] == {"id": group, "name": "测试组"}
    assert event["actor"] == {"id": "muse-instance-1", "name": None}
    assert event["detail"] == {"stateSequence": 1, "leaseUntil": first["leaseUntil"]}
    with pytest.raises(WorkflowError) as exc:
        _accept(service, group, event=event_id, status="paused")
    assert exc.value.status == 409
    assert len(_events(store)) == 1
    assert _accept(service, group, status="completed")["stateSequence"] == 2
    assert _accept(service, group, actor="muse-instance-2")["stateSequence"] == 1
    assert _accept(service, str(uuid4()))["stateSequence"] == 1


def test_group_status_same_key_is_serialized_across_processes_and_retries(tmp_path):
    service, store = _service(tmp_path)
    group = str(uuid4())
    with ThreadPoolExecutor(max_workers=12) as pool:
        receipts = list(pool.map(lambda _: _accept(service, group), range(20)))
    assert sorted(receipt["stateSequence"] for receipt in receipts) == list(range(1, 21))
    other = _accept(service, group, actor="muse-instance-2")
    queue = ReportingOutbox(store)
    second_process = ReportingOutbox(WorkflowStore(store.path, reporting_enabled=True))
    first = queue.reserve(0)
    assert first["eventId"] == next(r["eventId"] for r in receipts if r["stateSequence"] == 1)
    independent = second_process.reserve(0)
    assert independent["eventId"] == other["eventId"]
    assert second_process.reserve(0) is None
    # Reclaiming an expired lease can resend the same event, never sequence 2.
    retry = second_process.reserve(31)
    assert retry["eventId"] == first["eventId"] and retry["payload"] == first["payload"]
    assert not queue.finish(first, accepted_at="2026-12-02T04:00:00Z", current=31)
    assert second_process.finish(retry, accepted_at="2026-12-02T04:00:00Z", current=31)
    next_event = queue.reserve(31)
    assert next_event["eventId"] == next(r["eventId"] for r in receipts if r["stateSequence"] == 2)


def test_group_status_conflict_blocks_only_that_key_and_preserves_events(tmp_path):
    service, store = _service(tmp_path)
    group = str(uuid4())
    first = _accept(service, group)
    second = _accept(service, group, status="paused")
    other = _accept(service, group, actor="muse-instance-2")
    elsewhere = _accept(service, str(uuid4()))
    queue = ReportingOutbox(store)
    entry = queue.reserve(0)
    assert entry["eventId"] == first["eventId"]
    assert queue.finish(entry, error="conflict", current=0)
    assert queue.reserve(3)["eventId"] == other["eventId"]
    assert queue.reserve(3)["eventId"] == elsewhere["eventId"]
    with pytest.raises(WorkflowError) as exc:
        _accept(service, group, status="idle")
    assert exc.value.status == 409
    assert _accept(service, group, event=first["eventId"]) == first
    assert {item["eventId"] for item in _events(store)} == {
        first["eventId"], second["eventId"], other["eventId"], elsewhere["eventId"]}
    principal = Principal("scope", frozenset({"group.read", "ai.group_status.write"}))
    assert service.read(group_id=group, actor_id="muse-instance-1", principal=principal)["delivery"] == "conflict"
    with store.transaction() as db:
        assert db.execute("SELECT blocked_reason FROM workflow_reporting_group_state WHERE group_id=? AND actor_id=?",
                          (group, "muse-instance-1")).fetchone()[0] == "conflict"


def test_group_status_ack_and_delivery_cursor_commit_atomically(tmp_path):
    service, store = _service(tmp_path)
    group = str(uuid4())
    first = _accept(service, group)
    _accept(service, group, status="paused")
    queue = ReportingOutbox(store)
    entry = queue.reserve(0)
    with store.transaction() as db:
        db.execute("UPDATE workflow_reporting_group_state SET delivered_sequence=5 WHERE group_id=?", (group,))
    with pytest.raises(WorkflowStoreUnavailable):
        queue.finish(entry, accepted_at="2026-12-02T04:00:00Z", current=0)
    with store.transaction() as db:
        assert db.execute("SELECT status FROM workflow_reporting_outbox WHERE event_id=?",
                          (first["eventId"],)).fetchone()[0] == "pending"
    assert queue.reserve(31) is None


def test_expired_group_status_is_unconfirmed_not_completed(tmp_path, monkeypatch):
    from datetime import timezone
    service, _ = _service(tmp_path)
    group = str(uuid4())
    _accept(service, group, status="working")
    class Future(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2099, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("app.modules.ai_workflow.group_status.datetime", Future)
    principal = Principal("scope", frozenset({"group.read", "ai.group_status.write"}))
    result = service.read(group_id=group, actor_id="muse-instance-1", principal=principal)
    assert result["status"] == "working" and result["leaseState"] == "unconfirmed"


def test_unindexed_snapshot_and_group_status_cannot_bypass_delivery_gate(tmp_path):
    _, store = _service(tmp_path)
    _, _, regular = {}, {}, work_event({}, {"product_id": "manual:12345678", "group_id": None}, str(uuid4()), "working")
    snapshot = {**regular, "eventId": str(uuid4()), "eventType": "group.snapshot"}
    group_status = {**regular, "eventId": str(uuid4()), "eventType": "group.status"}
    with store.transaction() as db:
        store.enqueue_locked(db, snapshot)
        store.enqueue_locked(db, group_status)
        store.enqueue_locked(db, regular)
    queue = ReportingOutbox(store)
    assert queue.reserve(0, allow_snapshots=True)["eventId"] == regular["eventId"]
    assert queue.reserve(0, allow_snapshots=True) is None


def test_group_status_http_permissions_scope_and_input_validation(tmp_path):
    group = str(uuid4())
    principal = Principal("scope", frozenset({"group.read", "ai.group_status.write"}), frozenset({group}))
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: principal
    settings = Settings(_env_file=None, ai_workflow_file=tmp_path / "http.sqlite3",
                        enable_group_writes=False, enable_product_writes=False, reporting_enabled=False)
    body = {"eventId": str(uuid4()), "groupId": group, "actorId": "muse-instance-1", "status": "working"}
    query = {"groupId": group, "actorId": "muse-instance-1"}
    with patch("app.modules.ai_workflow.api.get_settings", return_value=settings), \
         patch("app.modules.ai_workflow.api.get_database_engine", return_value=_GroupEngine()), TestClient(app) as client:
        assert client.get("/api/v1/ai-workflow/group-status", params=query).status_code == 404
        assert not settings.ai_workflow_file.exists()
        response = client.post("/api/v1/ai-workflow/group-status", json=body)
        assert response.status_code == 200 and response.json()["stateSequence"] == 1
        assert client.post("/api/v1/ai-workflow/group-status", json=body).json() == response.json()
        pending = client.get("/api/v1/ai-workflow/group-status", params=query).json()
        assert pending["delivery"] == "pending" and pending["leaseState"] == "active"
        queue = ReportingOutbox(WorkflowStore(settings.ai_workflow_file, reporting_enabled=True))
        entry = queue.reserve(0)
        assert queue.finish(entry, accepted_at="2026-12-02T04:00:00Z", current=0)
        delivered = client.get("/api/v1/ai-workflow/group-status", params=query).json()
        assert delivered["delivery"] == "delivered" and delivered["deliveredSequence"] == 1
        assert client.get("/api/v1/ai-workflow/group-status", params={**query, "groupId": str(uuid4())}).status_code == 403
        assert client.post("/api/v1/ai-workflow/group-status", json={**body, "groupId": str(uuid4())}).status_code == 403
        assert client.post("/api/v1/ai-workflow/group-status", json={**body, "ttlSeconds": 29}).status_code == 422
        assert client.post("/api/v1/ai-workflow/group-status", json={**body, "ttlSeconds": True}).status_code == 422
        assert client.post("/api/v1/ai-workflow/group-status", json={**body, "actorId": "Bearer secret"}).status_code == 422
    app.dependency_overrides[require_api_access] = lambda: Principal("read", frozenset({"group.read"}))
    with patch("app.modules.ai_workflow.api.get_settings", return_value=settings), TestClient(app) as client:
        assert client.post("/api/v1/ai-workflow/group-status", json=body).status_code == 403
        assert client.get("/api/v1/ai-workflow/group-status", params=query).status_code == 403


@pytest.mark.skipif(os.environ.get("PDC_RUN_REPORTING_STRESS") != "1", reason="explicit isolated stress run only")
def test_many_group_statuses_preserve_per_actor_order_without_global_lock(tmp_path):
    service, store = _service(tmp_path)
    groups = [str(uuid4()) for _ in range(5)]
    keys = [(group, f"muse-{number}") for group in groups for number in range(10)]
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=20) as pool:
        receipts = list(pool.map(lambda key: _accept(service, key[0], actor=key[1]), keys * 20))
    assert len(receipts) == 1000
    queue = ReportingOutbox(store)
    for expected in range(1, 21):
        with ThreadPoolExecutor(max_workers=20) as pool:
            items = list(pool.map(lambda _: queue.reserve(0), keys))
        assert all(items) and len({item["eventId"] for item in items}) == len(keys)
        events = [json.loads(item["payload"]) for item in items]
        assert all(event["detail"]["stateSequence"] == expected for event in events)
        assert len({(event["group"]["id"], event["actor"]["id"]) for event in events}) == len(keys)
        with ThreadPoolExecutor(max_workers=20) as pool:
            assert all(pool.map(lambda item: queue.finish(item, accepted_at="2026-12-02T04:00:00Z", current=0), items))
    assert queue.reserve(0) is None
    print(f"GROUP_STATUS_STRESS events=1000 groups=5 actors_per_group=10 concurrency=20 errors=0 seconds={time.perf_counter()-started:.2f}")
