"""Typed work uses the existing product claim. Only immutable observations leave this service."""
from contextlib import nullcontext
from datetime import datetime
import hashlib
import json
import logging
import time
from uuid import uuid4

import httpx

from ..ledger_client import ledger_request
from ..listing_closure.store import ClosureError
from .reporting import ReportingDispatcher

log = logging.getLogger(__name__)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def remote(settings, method, path, *, client=None, **kwargs):
    if not settings.ai_ledger_token_file:
        raise ClosureError(503, "商品库任务账本尚未接入")
    try:
        with (nullcontext(client) if client else httpx.Client(timeout=8, trust_env=False)) as client:
            request = ledger_request(client, settings, settings.ai_ledger_token_file)
            suffix = "/products/" + settings.listing_ledger_source + path if path else ""
            return request(method, suffix, **kwargs)
    except (OSError, httpx.HTTPError, ValueError, TypeError):
        raise ClosureError(503, "任务账本暂不可用，请按原编号核对") from None


def head(state):
    return state.get("ledgerHeads", {}).get(state.get("ledgerKind"))


def fields(state):
    item = head(state)
    if not item:
        return {}
    return {k: item[k] for k in ("kind", "taskId", "sequence", "step", "ruleVersion")}


# The top-level working copy is retained for existing callers and untyped in-flight
# jobs. Park only its attempt-specific fields when another type becomes current.
_WORK_FIELDS = ("status", "actor", "attemptId", "leaseUntil", "reportTaskId", "reportStateSequence",
                "failureCount", "failureReason", "lastFailureAt", "updatedAt")


def focus(state, kind):
    if kind == state.get("ledgerKind"):
        return
    current = head(state)
    if current:
        current["workV1"] = {k: state[k] for k in _WORK_FIELDS if k in state}
    for key in _WORK_FIELDS:
        state.pop(key, None)
    state.update(ledgerKind=kind, status="pending", failureCount=0, failureReason="")
    if item := head(state):
        state.update(item.pop("workV1", {}))


def select_attempt(state, attempt_id):
    if state.get("attemptId") == attempt_id or state.get("status") == "routing":
        return
    for kind, item in state.get("ledgerHeads", {}).items():
        if item.get("workV1", {}).get("attemptId") == attempt_id:
            focus(state, kind)
            return


def tasks(state, at):
    for item in state.get("ledgerHeads", {}).values():
        row = {k: item[k] for k in ("kind", "taskId", "state", "step", "sequence", "ruleVersion", "label", "answer", "automatic", "outcome", "revision")
               if k in item}
        details = state if item is head(state) else item.get("workV1", {})
        if row["state"] in ("review", "failed", "retry") and details.get("failureReason"):
            row["reason"] = details["failureReason"]
        if row["state"] == "running":
            lease = details.get("leaseUntil")
            row["leaseUntil"] = lease
            if lease and datetime.fromisoformat(lease) <= at:
                row["state"] = "retry"
        yield row


def start(state, rule, source, previous, attempt_id):
    from .service import WorkflowError
    kind = rule["kind"]
    entries = state.setdefault("ledgerHeads", {})
    existing = entries.get(kind)
    if "pinnedTaskId" in rule and (not existing or existing["taskId"] != rule["pinnedTaskId"]
                                   or existing["state"] not in ("retry", "review", "running")):
        raise WorkflowError(409, "任务已变化，请回读最新结果")
    if existing and existing.get("automatic") and not rule.get("automatic"):
        raise WorkflowError(409, "预检已由软件自动记账，请直接查看预检结果")
    if existing and existing["source"] != source:
        raise WorkflowError(409, "商品库来源已变化，请核对原账本")
    if existing and existing["state"] in ("retry", "review", "running"):
        if previous or attempt_id == existing["attemptId"]:
            raise WorkflowError(409, "原任务待续办，请使用新的领取编号")
    else:
        if previous != (existing and existing["taskId"]):
            raise WorkflowError(409, "请回读该类型上轮结果，确需返工时带上原任务号")
        entries[kind] = dict(taskId=str(uuid4()), source=source, kind=kind, ruleVersion=rule["version"],
                             label=rule.get("label", ""), steps=rule["steps"], outcomes=rule["outcomes"], previousTaskId=previous,
                             previousEventId=f'{previous}:{existing["sequence"]}' if existing else None,
                             sequence=0, step=rule["steps"][0])
    entries[kind]["claimPreviousId"] = previous
    state["ledgerKind"] = kind


def observe(db, state, stage, *, step=None, outcome=None, reason=None, evidence=None):
    from .service import WorkflowError
    item = head(state)
    if not item:
        return
    steps = item["steps"]
    if stage == "completed":
        step = steps[-1]
        if outcome is None and len(item["outcomes"]) == 1:
            outcome = item["outcomes"][0]
        if outcome not in item["outcomes"]:
            raise WorkflowError(422, "请选择领取时约定的完成结果")
    elif outcome:
        raise WorkflowError(422, "未完成不能填完成结果")
    if step is not None and (step not in steps or steps.index(step) < steps.index(item["step"])):
        raise WorkflowError(409, "步骤与领取时约定不符，请回读原任务")
    item.update(sequence=item["sequence"] + 1, state=stage, step=step or item["step"],
                attemptId=state["attemptId"])
    if outcome:
        item["outcome"] = outcome
    event = dict(**fields(state), eventId=f'{item["taskId"]}:{item["sequence"]}',
                 productId=state["productId"], groupId=state["stageGroupId"],
                 actorRef=digest(state["actor"]), attemptId=state["attemptId"],
                 observedAt=int(datetime.fromisoformat(state["updatedAt"]).timestamp()),
                 previousTaskId=item["previousTaskId"], state=stage, reason=reason,
                 outcome=outcome, evidenceSha256=evidence,
                 leaseUntil=int(datetime.fromisoformat(state["leaseUntil"]).timestamp()) if stage == "running" else None)
    # Same SQLite commit as claim / result. The original reporting dispatcher only takes 'pending'.
    seq = item["sequence"]
    previous = f'{item["taskId"]}:{seq-1}' if seq > 1 else item.get("previousEventId")
    envelope = {"source": item["source"], "event": event, "previousEventId": previous}
    db.execute("INSERT INTO workflow_reporting_outbox(event_id,payload,status) VALUES(?,?,'ledger')",
               (event["eventId"], json.dumps(envelope, separators=(",", ":"))))


# Interleave both kinds of pending work without sorting the backlog on each delivery.
DELIVERY_SQL = """
SELECT sequence,payload,attempts FROM workflow_reporting_outbox o INDEXED BY workflow_ledger_delivery
WHERE status IN ('ledger','precheck') AND available_at<=? AND (lease_until IS NULL OR lease_until<=?)
  AND (status!='precheck' OR NOT EXISTS (
       SELECT 1 FROM workflow_reporting_outbox earlier WHERE earlier.status='precheck'
         AND json_extract(earlier.payload,'$.precheck.productId')=json_extract(o.payload,'$.precheck.productId')
         AND json_extract(earlier.payload,'$.precheck.revision')<json_extract(o.payload,'$.precheck.revision')))
  AND NOT EXISTS (SELECT 1 FROM workflow_reporting_outbox prev
                  WHERE prev.event_id=json_extract(o.payload,'$.previousEventId'))
ORDER BY sequence LIMIT 1
"""


class LedgerDispatcher(ReportingDispatcher):
    """Use the existing outbox, with independent delivery and backoff per failed record."""
    def __init__(self, store, settings, *, transport=None):
        super().__init__(store, settings, transport=transport)
        self.thread.name = "product-workflow-ledger"
        self.settings = settings

    def deliver_once(self):
        now = time.time()
        store = self.outbox.store
        with store.transaction() as db:
            # Only wait for this task's predecessor. event_id is already unique and indexed.
            row = db.execute(DELIVERY_SQL, (now, now)).fetchone()
            if row is None:
                return False
            index, payload, attempts = row
            lease = str(uuid4())
            db.execute("UPDATE workflow_reporting_outbox SET lease_id=?,lease_until=? WHERE sequence=?",
                       (lease, now+30, index))
        error = "unavailable"
        try:
            data = json.loads(payload)
            if data["source"] != self.settings.listing_ledger_source:
                raise ValueError()
            if "precheck" in data:
                from ..prechecks.ledger import definition, materialize
                rule = definition(self, data["source"])
                with store.transaction() as db:
                    if db.execute("DELETE FROM workflow_reporting_outbox WHERE sequence=? AND lease_id=?",
                                  (index, lease)).rowcount:
                        materialize(store, db, data["precheck"], rule)
                return True
            event = data["event"]
            ack = remote(self.settings, "POST", "/events", client=self.client.client, json=event)
            keys = ("taskId", "sequence", "step", "eventId", "state", "attemptId", "kind", "productId")
            if ack.get("source") == data["source"] and all(ack.get(k) == event[k] for k in keys):
                error = None
            else:
                error = "mismatch"
        except ClosureError as exc:
            error = "http_" + str(exc.status)
        except (KeyError, ValueError, TypeError, AttributeError):
            error = "invalid"
        with store.transaction() as db:
            if not error:
                db.execute("DELETE FROM workflow_reporting_outbox WHERE sequence=? AND status='ledger' AND lease_id=?",
                           (index, lease))
            else:
                log.warning("商品任务账本待补传（%s）", error)
                db.execute("UPDATE workflow_reporting_outbox SET attempts=attempts+1,available_at=?,"
                           "lease_id=NULL,lease_until=NULL,last_error=? WHERE sequence=? AND lease_id=?",
                           (now+min(300, 2**min(attempts+1, 9)), error, index, lease))
        return True
