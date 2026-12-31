"""Mirror accepted, new precheck revisions through the existing product ledger outbox."""
from datetime import datetime
import json
import logging
from queue import Empty, SimpleQueue
from uuid import uuid4

from ..ai_workflow import ledger
from ..ai_workflow.store import WorkflowStoreUnavailable

log = logging.getLogger(__name__)
_DEFINITION = dict(label="商品库自动预检", completion="按本轮商品预检回执核对结果",
                   steps=["check", "verify"], outcomes=["ready", "needs_completion", "needs_category"])


class PrecheckReceipts:
    def __init__(self, store):
        self.store = store
        self.pending = SimpleQueue()

    def record(self, claim, result, at, group):
        product_id, revision = claim["product_id"], claim["revision"]
        self.pending.put(dict(source=self.store.ledger_source, productId=product_id, revision=revision,
                              observedAt=at.isoformat(), groupId=group, status=result.get("status"),
                              evidence=ledger.digest(result)))
        self.flush()

    def flush(self):
        while True:
            try:
                data = self.pending.get_nowait()
            except Empty:
                return
            try:
                with self.store.transaction() as db:
                    key = "check:" + ledger.digest([data["source"], data["productId"], data["revision"]])
                    db.execute("INSERT OR IGNORE INTO workflow_reporting_outbox(event_id,payload,status) "
                               "VALUES(?,?,'precheck')", (key, json.dumps(dict(precheck=data, source=data["source"]))))
            except WorkflowStoreUnavailable:
                self.pending.put(data)
                log.warning("预检已保存，本地账本暂不可写，稍后补记")
                return


def definition(dispatcher, source):
    # Pin a real product type allocated by Operations, not a category name or guessed ID.
    if not getattr(dispatcher, "check_rule", None):
        body = dict(**_DEFINITION, actorRef=ledger.digest("pdc-precheck"),
                    eventId="precheck:" + ledger.digest([source, _DEFINITION]))
        reply = ledger.remote(dispatcher.settings, "POST", "/types", client=dispatcher.client.client, json=body)
        if reply.get("source") != source or any(reply.get(k) != v for k, v in _DEFINITION.items()):
            raise ValueError("预检任务规则不匹配")
        dispatcher.check_rule = dict(reply, automatic=True)
    return dispatcher.check_rule


def materialize(store, db, data, rule):
    from ..ai_workflow.service import LEASE, _new_state
    pid, source, kind = data["productId"], data["source"], rule["kind"]
    state = store.get_locked(db, pid) or _new_state(dict(product_id=pid, group_id=data["groupId"], group_name=None))
    heads = state.setdefault("ledgerHeads", {})
    prior = heads.get(kind)
    if prior and (not prior.get("automatic") or prior["source"] != source):
        raise ValueError("预检任务类型与原记录冲突")
    if prior and prior.get("revision", -1) >= data["revision"]:
        return
    # Never overwrite an AI lease or a human review of the same type.
    if prior and prior["state"] not in ("completed", "failed"):
        raise ValueError("同类任务仍在处理")
    at = datetime.fromisoformat(data["observedAt"])
    attempt = str(uuid4())
    snapshot = dict(productId=pid, actor="pdc-precheck", stageGroupId=data["groupId"],
                    updatedAt=at.isoformat(), leaseUntil=(at + LEASE).isoformat(),
                    attemptId=attempt, ledgerHeads=heads)
    ledger.start(snapshot, rule, source, prior and prior["taskId"], attempt)
    item = ledger.head(snapshot)
    item.update(revision=data["revision"], automatic=True)
    ledger.observe(db, snapshot, "running")
    outcome = data["status"]
    if outcome in rule["outcomes"]:
        ledger.observe(db, snapshot, "completed", outcome=outcome, evidence=data["evidence"])
    else:
        ledger.observe(db, snapshot, "failed", reason="system", evidence=data["evidence"])
    store.put_locked(db, state)
