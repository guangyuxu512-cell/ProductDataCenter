"""Transport failures use the typed workflow outbox, never re-execute business operations."""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.modules.ai_workflow import ledger
from app.modules.ai_workflow.reporting import ReportingOutbox
from app.modules.ai_workflow.store import WorkflowStore
from app.modules.listing_closure.store import ClosureError


def test_restart_wrong_receipts_missing_ack_and_delayed_predecessor(tmp_path):
    path = tmp_path / "flow.db"
    key = tmp_path / "key"
    key.write_text(uuid4().hex, encoding="utf-8")
    settings = Settings(_env_file=None, ai_ledger_token_file=key, listing_ledger_base_url="https://ops.invalid")
    store = WorkflowStore(path, reporting_enabled=True, ledger_source="pdc")
    rule = dict(kind="pl_" + uuid4().hex, version=1, steps=["work", "verify"], outcomes=["verified"])
    stamp = datetime.now(timezone.utc)
    state = dict(productId="manual:12345678", actor="simulated", updatedAt=stamp.isoformat(),
                 leaseUntil=(stamp+timedelta(minutes=30)).isoformat(), stageGroupId=None)

    def enqueue(db, item):
        item["attemptId"] = str(uuid4())
        ledger.start(item, rule, "pdc", None, item["attemptId"])
        ledger.observe(db, item, "running")
        ledger.observe(db, item, "completed", evidence="d"*64)
        return ledger.head(item)["taskId"]

    with store.transaction() as db:
        first = enqueue(db, state)
        second = enqueue(db, dict(state, productId="123456789", ledgerHeads={}))
    assert ReportingOutbox(store).reserve() is None  # Existing reporting consumer cannot steal events.
    sent = []

    def received(req):
        assert req.url.path == "/api/v1/task-ledger/products/pdc/events"
        data = json.loads(req.content)
        assert "actor" not in data and "simulated" not in req.content.decode()
        sent.append(data)
        if len(sent) == 1:
            raise httpx.ReadTimeout("lost ACK")
        if len(sent) == 4:
            return httpx.Response(200, json=dict(data, taskId=str(uuid4()), source="pdc"))
        if len(sent) == 5:
            return httpx.Response(403)
        return httpx.Response(200, json=dict(data, source="pdc"))

    def deliver():
        d = ledger.LedgerDispatcher(WorkflowStore(path, ledger_source="pdc"), settings,
                                    transport=httpx.MockTransport(received))
        try:
            return d.deliver_once()
        finally:
            d.client.close()

    assert deliver()
    for _ in range(2):
        assert deliver()
    assert [r["taskId"] for r in sent] == [first, second, second]
    assert not deliver()
    for index in range(3):
        with store.transaction() as db:
            assert db.execute("SELECT COUNT(*) FROM workflow_reporting_outbox").fetchone()[0] == 2
            db.execute("UPDATE workflow_reporting_outbox SET available_at=0")
        assert deliver()
    assert sent[0] == sent[3] == sent[4] == sent[5]
    assert deliver() and sent[-1]["sequence"] == 2 and sent[-1]["taskId"] == first
    assert not deliver()


def test_disabled_and_untrusted_ledger_never_contact_origin(tmp_path):
    def unexpected(req):
        pytest.fail("unexpected network operation")

    with httpx.Client(transport=httpx.MockTransport(unexpected)) as client:
        for settings in (Settings(_env_file=None),
                         Settings(_env_file=None, ai_ledger_token_file=tmp_path/"unused",
                                  listing_ledger_base_url="http://ops.invalid")):
            with pytest.raises(ClosureError) as exc:
                ledger.remote(settings, "GET", "/types", client=client)
            assert exc.value.status == 503


def test_precheck_rounds_survive_local_failure_and_lost_ack_without_duplicating_ai(tmp_path, monkeypatch):
    from app.modules.prechecks.ledger import PrecheckReceipts
    from app.modules.ai_workflow.store import WorkflowStoreUnavailable

    key = tmp_path / "key"
    key.write_text(uuid4().hex, encoding="utf-8")
    settings = Settings(_env_file=None, ai_ledger_token_file=key, listing_ledger_base_url="https://ops.invalid")
    store = WorkflowStore(tmp_path / "workflow.sqlite", ledger_source="pdc")
    receipts = PrecheckReceipts(store)
    pid, other = "manual:11111111", "manual:22222222"
    stamp = datetime.now(timezone.utc)
    first = dict(product_id=pid, revision=1)
    prepared = dict(status="ready", issues=[])
    with monkeypatch.context() as fault:
        def offline():
            raise WorkflowStoreUnavailable()
        fault.setattr(store, "transaction", offline)
        receipts.record(first, prepared, stamp, None)
    receipts.flush()
    receipts.record(first, prepared, stamp, None)
    receipts.record(dict(product_id=pid, revision=2), {"status": "needs_completion"}, stamp, None)
    receipts.record(dict(product_id=other, revision=3), {"status": "failed"}, stamp, None)
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM workflow_reporting_outbox WHERE status='precheck'").fetchone()[0] == 3
        plan = " ".join(row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + ledger.DELIVERY_SQL, (1, 1)))
        assert "workflow_ledger_delivery" in plan and "workflow_precheck_round" in plan
        assert "TEMP B-TREE" not in plan

    kind = "pl_" + uuid4().hex
    definitions, sent = [], []
    def handle(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/types"):
            definitions.append(body["eventId"])
            if len(definitions) == 1:
                return httpx.Response(503)
            return httpx.Response(200, json=dict(body, kind=kind, version=1, source="pdc"))
        assert request.url.path.endswith("/events")
        sent.append(body)
        if len(sent) == 1:
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json=dict(body, source="pdc"))

    def drain():
        dispatcher = ledger.LedgerDispatcher(WorkflowStore(store.path, ledger_source="pdc"),
                                             settings, transport=httpx.MockTransport(handle))
        try:
            for _ in range(16):
                if not dispatcher.deliver_once():
                    return
            pytest.fail("outbox loop")
        finally:
            dispatcher.client.close()

    drain()
    assert len(sent) == 1 and sent[0]["productId"] == other
    with store.transaction() as db:
        db.execute("UPDATE workflow_reporting_outbox SET available_at=0")
    drain()
    assert len(set(definitions)) == 1
    assert sent[0] == sent[1]
    accepted = sent[1:]
    assert len({e["eventId"] for e in accepted}) == len(accepted) == 6
    assert len({e["taskId"] for e in accepted}) == 3
    rows = [e for e in accepted if e["productId"] == pid]
    assert [e["state"] for e in rows] == ["running", "completed"] * 2
    assert rows[2]["previousTaskId"] == rows[1]["taskId"]
    assert rows[1]["outcome"] == "ready" and rows[3]["outcome"] == "needs_completion"
    assert [e["state"] for e in accepted if e["productId"] == other] == ["running", "failed"]
    receipts.record(first, prepared, stamp, None)
    drain()
    assert len(sent) == 7 and not store.review_ids()
