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
