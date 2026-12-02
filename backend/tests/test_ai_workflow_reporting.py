import json
import os
import time
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.modules.ai_workflow.reporting import (
    ReportingClient, ReportingLookupError, ReportingOutbox, move_context, result_event, routing_event, work_event,
)
from app.modules.ai_workflow.store import WorkflowStore
from app.modules.ai_workflow.group_snapshot import (
    GroupSnapshot, SnapshotReconciler, SnapshotUnavailable, _check_scope, _detail, _detail_size, _parts, _remote_parts,
)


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


def test_snapshot_parts_respect_count_and_actual_escaped_utf8_limit():
    snapshot = str(uuid4())
    groups = [{"id": str(uuid4()), "name": "长分组名称" * 16, "productCount": i} for i in range(123)]
    chunks = _parts(snapshot, groups)
    assert sum(map(len, chunks)) == len(groups)
    assert all(len(chunk) <= 50 for chunk in chunks)
    assert all(_detail_size(_detail(snapshot, 1, index, len(chunks), chunk)) <= 16 * 1024
               for index, chunk in enumerate(chunks))
    assert _parts(snapshot, []) == [[]]


def test_snapshot_ten_thousand_groups_form_two_hundred_complete_parts():
    snapshot = str(uuid4())
    groups = [{"id": str(uuid4()), "name": f"group-{i}", "productCount": i} for i in range(10_000)]
    chunks = _parts(snapshot, groups)
    assert len(chunks) == 200
    assert all(len(chunk) == 50 for chunk in chunks)
    assert [group for chunk in chunks for group in chunk] == groups
    assert all(_detail_size(_detail(snapshot, 1, index, len(chunks), chunk)) <= 16 * 1024
               for index, chunk in enumerate(chunks))


def test_snapshot_rejects_collection_beyond_receiver_part_limit(monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._MAX_PARTS", 2)
    groups = [{"id": str(uuid4()), "name": "group", "productCount": 1} for _ in range(101)]
    with pytest.raises(SnapshotUnavailable, match="too_many_snapshot_parts"):
        _parts(str(uuid4()), groups)


def test_snapshot_gate_never_blocks_normal_workflow_events(tmp_path):
    store = WorkflowStore(tmp_path / "snapshot-gate.sqlite3", reporting_enabled=True)
    _, _, snapshot = make_work_event()
    snapshot["eventType"] = "group.snapshot"
    _, _, regular = make_work_event()
    with store.transaction() as db:
        store.enqueue_locked(db, snapshot)
        db.execute("INSERT INTO workflow_reporting_snapshot_parts VALUES(?,?,?)", (snapshot["eventId"], 1, 0))
        store.enqueue_locked(db, regular)
    queue = ReportingOutbox(store)
    first = queue.reserve(0)
    assert first["eventId"] == regular["eventId"] and not first["snapshot"]
    assert queue.finish(first, accepted_at="2026-12-02T04:00:00Z", current=0)
    assert queue.reserve(0) is None
    released = queue.reserve(0, allow_snapshots=True)
    assert released["eventId"] == snapshot["eventId"] and released["snapshot"]


def test_snapshot_conflict_blocks_all_senders_but_not_regular_events(tmp_path):
    path = tmp_path / "snapshot-conflict.sqlite3"
    store = WorkflowStore(path, reporting_enabled=True)
    _, _, snapshot = make_work_event()
    snapshot["eventType"] = "group.snapshot"
    _, _, regular = make_work_event()
    with store.transaction() as db:
        store.enqueue_locked(db, snapshot)
        db.execute("INSERT INTO workflow_reporting_snapshot_parts VALUES(?,?,?)", (snapshot["eventId"], 1, 0))
        store.enqueue_locked(db, regular)
    first = ReportingOutbox(store).reserve(0, allow_snapshots=True)
    assert first["eventId"] == snapshot["eventId"]
    assert ReportingOutbox(store).finish(first, error="conflict", current=0)
    other_process = ReportingOutbox(WorkflowStore(path, reporting_enabled=True))
    following = other_process.reserve(3, allow_snapshots=True)
    assert following["eventId"] == regular["eventId"]
    assert other_process.finish(following, accepted_at="2026-12-02T04:00:00Z", current=3)
    assert other_process.reserve(100, allow_snapshots=True) is None


def _seed_snapshot(store, sequence=1, statuses=("sent", "pending")):
    snapshot = str(uuid4())
    occurred = "2026-12-02T04:00:00+00:00"
    parts = []
    with store.transaction() as db:
        db.execute("INSERT INTO workflow_reporting_snapshots VALUES(?,?,?,?)",
                   (snapshot, sequence, occurred, len(statuses)))
        db.execute("INSERT INTO workflow_reporting_snapshot_meta(collection,sequence,last_sample_at) VALUES(?,?,?) "
                   "ON CONFLICT(collection) DO UPDATE SET sequence=excluded.sequence",
                   ("product-groups", sequence, 0))
        for index, status in enumerate(statuses):
            _, _, event = make_work_event()
            event["eventType"] = "group.snapshot"
            store.enqueue_locked(db, event)
            db.execute("UPDATE workflow_reporting_outbox SET status=? WHERE event_id=?", (status, event["eventId"]))
            db.execute("INSERT INTO workflow_reporting_snapshot_parts VALUES(?,?,?)", (event["eventId"], sequence, index))
            parts.append({"partIndex": index, "eventId": event["eventId"]})
    return snapshot, occurred, parts


class _ScopeEngine:
    def connect(self):
        return nullcontext(None)


class _SnapshotClient:
    def __init__(self, maximum, snapshot_id=None, snapshots=None):
        self.maximum = maximum
        self.snapshot_id = snapshot_id
        self.snapshots = snapshots or {}

    def lookup(self, path, *, missing_ok=False):
        if path.endswith("/watermark"):
            return {"source": "product-library", "collection": "product-groups",
                    "maxSnapshotSequence": self.maximum, "maxSnapshotId": self.snapshot_id,
                    "currentSnapshotSequence": None, "currentSnapshotId": None}
        return self.snapshots.get(int(path.rsplit("/", 1)[1]))


def _remote_snapshot(sequence, snapshot, occurred, parts):
    return {"source": "product-library", "collection": "product-groups", "snapshotId": snapshot,
            "snapshotSequence": sequence, "occurredAt": occurred, "partCount": 2,
            "receivedParts": parts, "completed": len(parts) == 2, "groupCount": 1}


def test_snapshot_reconcile_accepts_matching_partial_and_keeps_original_events(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "snapshot.sqlite3", reporting_enabled=True)
    snapshot, occurred, parts = _seed_snapshot(store)
    client = _SnapshotClient(1, snapshot, {1: _remote_snapshot(1, snapshot, occurred, parts[:1])})
    assert SnapshotReconciler(_ScopeEngine(), store, client).reconcile() == 1
    pending = ReportingOutbox(store).reserve(0, allow_snapshots=True)
    assert pending["eventId"] == parts[1]["eventId"]


@pytest.mark.parametrize("kind", ["snapshot_id", "part_id", "receiver_behind", "payload_conflict"])
def test_snapshot_reconcile_fails_closed_on_conflicts(tmp_path, monkeypatch, kind):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "snapshot.sqlite3", reporting_enabled=True)
    snapshot, occurred, parts = _seed_snapshot(store)
    remote_parts = [dict(parts[0])]
    remote_id = snapshot
    maximum = 1
    if kind == "snapshot_id":
        remote_id = str(uuid4())
    if kind == "part_id":
        remote_parts[0]["eventId"] = str(uuid4())
    if kind == "receiver_behind":
        maximum, remote_id = None, None
    if kind == "payload_conflict":
        with store.transaction() as db:
            db.execute("UPDATE workflow_reporting_outbox SET last_error='conflict' WHERE event_id=?",
                       (parts[1]["eventId"],))
    client = _SnapshotClient(maximum, remote_id,
                             {1: _remote_snapshot(1, remote_id or snapshot, occurred, remote_parts)})
    with pytest.raises(SnapshotUnavailable):
        SnapshotReconciler(_ScopeEngine(), store, client).reconcile()
    assert ReportingOutbox(store).reserve(0) is None  # snapshots remain held
    assert ReportingOutbox(store).reserve(0, allow_snapshots=True) is None
    db = store._open(False)
    try:
        assert db.execute("SELECT blocked_reason FROM workflow_reporting_snapshot_meta "
                          "WHERE collection='product-groups'").fetchone()[0] == "conflict"
        assert db.execute("SELECT status FROM workflow_reporting_outbox WHERE event_id=?",
                          (parts[1]["eventId"],)).fetchone()[0] == "pending"
    finally:
        db.close()


def test_snapshot_reconcile_rejects_remote_ahead_of_older_local_backup(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "snapshot.sqlite3", reporting_enabled=True)
    _, _, parts = _seed_snapshot(store, statuses=("pending", "pending"))
    remote_id = str(uuid4())
    _, _, regular = make_work_event()
    with store.transaction() as db:
        store.enqueue_locked(db, regular)
    with pytest.raises(SnapshotUnavailable, match="local_history_missing"):
        SnapshotReconciler(_ScopeEngine(), store, _SnapshotClient(5, remote_id)).reconcile()
    db = store._open(False)
    try:
        assert db.execute("SELECT sequence,blocked_reason FROM workflow_reporting_snapshot_meta "
                          "WHERE collection='product-groups'").fetchone() == (1, "conflict")
        assert db.execute("SELECT count(*) FROM workflow_reporting_outbox WHERE status='pending'").fetchone()[0] == 3
    finally:
        db.close()
    assert ReportingOutbox(store).reserve(0, allow_snapshots=True)["eventId"] == regular["eventId"]
    assert all(part["eventId"] in {event["eventId"] for event in events(store)} for part in parts)


def test_snapshot_reconcile_rejects_empty_local_store_with_remote_history(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "empty-local.sqlite3", reporting_enabled=True)
    _, _, regular = make_work_event()
    with store.transaction() as db:
        store.enqueue_locked(db, regular)
    with pytest.raises(SnapshotUnavailable, match="local_history_missing"):
        SnapshotReconciler(_ScopeEngine(), store, _SnapshotClient(1, str(uuid4()))).reconcile()
    with store.transaction() as db:
        assert db.execute("SELECT sequence,blocked_reason FROM workflow_reporting_snapshot_meta "
                          "WHERE collection='product-groups'").fetchone() == (0, "conflict")
    assert ReportingOutbox(store).reserve(0, allow_snapshots=True)["eventId"] == regular["eventId"]


def test_snapshot_reconcile_rejects_gap_in_local_history(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "missing-local.sqlite3", reporting_enabled=True)
    snapshot, _, _ = _seed_snapshot(store, sequence=2, statuses=("pending", "pending"))
    with pytest.raises(SnapshotUnavailable, match="local_history_missing"):
        SnapshotReconciler(_ScopeEngine(), store, _SnapshotClient(2, snapshot)).reconcile()


def test_snapshot_reconcile_accepts_newer_locally_pending_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "local-ahead.sqlite3", reporting_enabled=True)
    first_id, occurred, first_parts = _seed_snapshot(store, statuses=("sent", "sent"))
    _, _, pending = _seed_snapshot(store, sequence=2, statuses=("pending", "pending"))
    client = _SnapshotClient(1, first_id, {1: _remote_snapshot(1, first_id, occurred, first_parts)})
    assert SnapshotReconciler(_ScopeEngine(), store, client).reconcile() == 1
    assert ReportingOutbox(store).reserve(0, allow_snapshots=True)["eventId"] == pending[0]["eventId"]


def test_snapshot_reconcile_rejects_missing_watermark_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "snapshot.sqlite3", reporting_enabled=True)
    snapshot, _, _ = _seed_snapshot(store, statuses=("pending", "pending"))
    with pytest.raises(SnapshotUnavailable, match="receiver_behind"):
        SnapshotReconciler(_ScopeEngine(), store, _SnapshotClient(1, snapshot)).reconcile()
    assert ReportingOutbox(store).reserve(100, allow_snapshots=True) is None


def test_snapshot_reconcile_rejects_different_current_snapshot_id(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "snapshot.sqlite3", reporting_enabled=True)
    snapshot, occurred, parts = _seed_snapshot(store)
    newest, _, _ = _seed_snapshot(store, sequence=2, statuses=("pending", "pending"))
    class Client(_SnapshotClient):
        def lookup(self, path, *, missing_ok=False):
            if path.endswith("/watermark"):
                return {"source": "product-library", "collection": "product-groups",
                        "maxSnapshotSequence": 2, "maxSnapshotId": newest,
                        "currentSnapshotSequence": 1, "currentSnapshotId": str(uuid4())}
            return _remote_snapshot(1, snapshot, occurred, parts[:1])
    with pytest.raises(SnapshotUnavailable, match="snapshot_identity_conflict"):
        SnapshotReconciler(_ScopeEngine(), store, Client(None)).reconcile()
    assert ReportingOutbox(store).reserve(100, allow_snapshots=True) is None


def test_snapshot_reconcile_audits_sent_history_when_remote_id_differs(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    store = WorkflowStore(tmp_path / "snapshot.sqlite3", reporting_enabled=True)
    snapshot, occurred, parts = _seed_snapshot(store, statuses=("sent", "sent"))
    different_id = str(uuid4())
    client = _SnapshotClient(1, snapshot, {1: _remote_snapshot(1, different_id, occurred, parts)})
    with pytest.raises(SnapshotUnavailable, match="snapshot_identity_conflict"):
        SnapshotReconciler(_ScopeEngine(), store, client).reconcile()
    db = store._open(False)
    try:
        assert db.execute("SELECT blocked_reason FROM workflow_reporting_snapshot_meta "
                          "WHERE collection='product-groups'").fetchone()[0] == "conflict"
    finally:
        db.close()


def test_snapshot_scope_rejects_row_level_security_or_missing_privileges():
    class Result:
        def all(self):
            return [("products", True, True), ("product_groups", False, True)]
    class Conn:
        def execute(self, statement):
            return Result()
    with pytest.raises(SnapshotUnavailable, match="scope_unverified"):
        _check_scope(Conn())


def test_snapshot_scope_failure_pauses_then_recovers_without_blocking_regular_events(tmp_path, monkeypatch):
    store = WorkflowStore(tmp_path / "scope.sqlite3", reporting_enabled=True)
    _, _, regular = make_work_event()
    with store.transaction() as db:
        store.enqueue_locked(db, regular)
    def invalid_scope(conn):
        raise SnapshotUnavailable("scope_unverified")
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", invalid_scope)
    reconciler = SnapshotReconciler(_ScopeEngine(), store, _SnapshotClient(None))
    with pytest.raises(SnapshotUnavailable):
        reconciler.reconcile()
    entry = ReportingOutbox(store).reserve(0, allow_snapshots=True)
    assert entry["eventId"] == regular["eventId"]
    assert ReportingOutbox(store).finish(entry, accepted_at="2026-12-02T04:00:00Z", current=0)
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    assert reconciler.reconcile() == 0
    db = store._open(False)
    try:
        assert db.execute("SELECT blocked_reason FROM workflow_reporting_snapshot_meta "
                          "WHERE collection='product-groups'").fetchone()[0] is None
    finally:
        db.close()


def test_empty_group_collection_emits_one_complete_empty_part(tmp_path):
    class Result:
        def __init__(self, rows): self.rows = rows
        def one(self): return self.rows[0]
        def all(self): return self.rows
        def mappings(self): return self
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def execution_options(self, **kwargs): return self
        def begin(self): return nullcontext()
        def execute(self, statement, params=None):
            sql = str(statement)
            if "pg_try_advisory_xact_lock" in sql:
                return Result([(True, datetime.now(timezone.utc))])
            if "pg_class" in sql:
                return Result([("products", False, True), ("product_groups", False, True)])
            if "FROM product_groups g" in sql:
                return Result([])
            raise AssertionError("unexpected SQL")
    class Engine:
        def connect(self): return Conn()
    store = WorkflowStore(tmp_path / "empty.sqlite3", reporting_enabled=True)
    result = GroupSnapshot(Engine(), store).capture(interval=0, current=100)
    assert result["groupCount"] == 0 and result["partCount"] == 1
    event = events(store)[0]
    assert event["eventType"] == "group.snapshot" and event["status"] == "observed"
    assert event["subject"] == {"type": "group_collection", "id": "product-groups"}
    assert event["detail"]["groups"] == [] and event["detail"]["partIndex"] == 0


def test_snapshot_lookup_uses_scoped_auth_and_never_follows_redirects(tmp_path):
    token = tmp_path / "reporting-token"
    token.write_text("synthetic-reporting-credential", encoding="utf-8")
    calls = []
    def receiver(request):
        calls.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer synthetic-reporting-credential"
        assert request.url.params["source"] == "product-library"
        assert request.url.params["collection"] == "product-groups"
        if request.url.path.endswith("/watermark"):
            return httpx.Response(200, json={"source": "product-library", "collection": "product-groups"})
        if request.url.path.endswith("/1"):
            return httpx.Response(404)
        return httpx.Response(302, headers={"Location": "https://elsewhere.invalid/"})
    client = ReportingClient(Settings(_env_file=None, reporting_base_url="https://reporting.invalid",
                                      reporting_token_file=token), transport=httpx.MockTransport(receiver))
    try:
        assert client.lookup("/api/v1/reporting/group-collections/watermark")["source"] == "product-library"
        assert client.lookup("/api/v1/reporting/group-collections/snapshots/1", missing_ok=True) is None
        with pytest.raises(ReportingLookupError):
            client.lookup("/api/v1/reporting/group-collections/snapshots/2", missing_ok=True)
        assert len(calls) == 3
    finally:
        client.close()


def test_snapshot_lookup_accepts_ten_thousand_received_parts(tmp_path):
    token = tmp_path / "reporting-token"
    token.write_text("synthetic-reporting-credential", encoding="utf-8")
    snapshot_id = str(uuid4())
    parts = [{"partIndex": i, "eventId": str(uuid4())} for i in range(10_000)]
    payload = {"source": "product-library", "collection": "product-groups", "snapshotId": snapshot_id,
               "snapshotSequence": 1, "occurredAt": "2026-12-02T04:00:00Z", "partCount": len(parts),
               "receivedParts": parts, "completed": True, "groupCount": 500_000}
    client = ReportingClient(Settings(_env_file=None, reporting_base_url="https://reporting.invalid",
                                      reporting_token_file=token),
                             transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)))
    try:
        response = client.lookup("/api/v1/reporting/group-collections/snapshots/1")
        received_id, _, count, received = _remote_parts(response, 1)
        assert received_id == snapshot_id and count == 10_000 and len(received) == 10_000
        assert all(received[part["partIndex"]] == part["eventId"] for part in parts)
    finally:
        client.close()


def test_oversized_snapshot_lookup_is_recoverable_and_preserves_regular_events(tmp_path, monkeypatch):
    monkeypatch.setattr("app.modules.ai_workflow.group_snapshot._check_scope", lambda conn: None)
    token = tmp_path / "reporting-token"
    token.write_text("synthetic-reporting-credential", encoding="utf-8")
    store = WorkflowStore(tmp_path / "oversized-lookup.sqlite3", reporting_enabled=True)
    _, _, regular = make_work_event()
    with store.transaction() as db:
        store.enqueue_locked(db, regular)
    replies = iter([httpx.Response(200, content=b" " * (2 * 1024 * 1024 + 1)),
                    httpx.Response(200, json={"source": "product-library", "collection": "product-groups",
                        "maxSnapshotSequence": None, "maxSnapshotId": None,
                        "currentSnapshotSequence": None, "currentSnapshotId": None})])
    client = ReportingClient(Settings(_env_file=None, reporting_base_url="https://reporting.invalid",
                                      reporting_token_file=token),
                             transport=httpx.MockTransport(lambda request: next(replies)))
    try:
        reconciler = SnapshotReconciler(_ScopeEngine(), store, client)
        with pytest.raises(ReportingLookupError, match="invalid_receipt"):
            reconciler.reconcile()
        with store.transaction() as db:
            assert db.execute("SELECT blocked_reason FROM workflow_reporting_snapshot_meta "
                              "WHERE collection='product-groups'").fetchone()[0] == "reconcile_required"
        assert ReportingOutbox(store).reserve(0, allow_snapshots=True)["eventId"] == regular["eventId"]
        assert reconciler.reconcile() == 0
        with store.transaction() as db:
            assert db.execute("SELECT blocked_reason FROM workflow_reporting_snapshot_meta "
                              "WHERE collection='product-groups'").fetchone()[0] is None
    finally:
        client.close()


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
