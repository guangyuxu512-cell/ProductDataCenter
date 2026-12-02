"""Durable, optional reporting of product-workflow transitions.

Only explicitly selected metadata is sent.  Product packages, free-form
failure reasons, credentials and the workflow's token owner never leave here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from threading import Event, Thread
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

import httpx

from .store import WorkflowStoreUnavailable

log = logging.getLogger(__name__)
_TASK_NAMESPACE = UUID("765fd048-c279-490b-8377-46465da9c954")
_SENSITIVE = re.compile(r"(?i)(?:https?://|bearer\s|token|cookie|session|authorization|pdc_[a-z0-9_-]+)")
_LONG_OPAQUE = re.compile(r"[A-Za-z0-9_-]{40,}")
_ENDPOINT = "/api/v1/reporting/events"


class ReportingLookupError(Exception):
    pass


def _safe_text(value, *, limit: int = 128) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    if _SENSITIVE.search(value) or _LONG_OPAQUE.search(value):
        return None
    return value


def product_context(product: dict) -> dict:
    group_id = product.get("group_id")
    return {
        "subject": {"type": "product", "id": product["product_id"],
                    "externalId": _safe_text(product.get("source_product_id"))},
        "group": ({"id": str(group_id), "name": _safe_text(product.get("group_name"))}
                  if group_id is not None else None),
    }


def task_id_for_existing(product_id: str, attempt_id: str) -> str:
    # Old running states have no task ID.  Do not change their attempt or owner.
    return str(uuid5(_TASK_NAMESPACE, json.dumps([product_id, attempt_id], separators=(",", ":"))))


def ensure_task(state: dict, product_id: str, attempt_id: str) -> str:
    if not state.get("reportTaskId"):
        state["reportTaskId"] = task_id_for_existing(product_id, attempt_id)
        state["reportStateSequence"] = 0
    return state["reportTaskId"]


def _event(event_type: str, context: dict, task_id: str | None, attempt_id: str | None,
           status: str, detail: dict) -> dict:
    return {"schemaVersion": "1.0", "eventId": str(uuid4()), "eventType": event_type,
            "source": "product-library", "occurredAt": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            "subject": context["subject"], "group": context["group"], "taskId": task_id,
            "attemptId": attempt_id, "actor": None, "status": status, "detail": detail}


def work_event(state: dict, product: dict, attempt_id: str, status: str) -> dict:
    task_id = ensure_task(state, product["product_id"], attempt_id)
    state["reportStateSequence"] = state.get("reportStateSequence", 0) + 1
    detail = {"stateSequence": state["reportStateSequence"]}
    if status == "working" and state.get("leaseUntil"):
        detail["leaseUntil"] = state["leaseUntil"]
    context = product_context(product)
    # The work-status contract uses only the product's internal ID.
    context["subject"] = {"type": "product", "id": product["product_id"]}
    return _event("work.status", context, task_id, attempt_id, status, detail)


def result_event(state: dict, product: dict, attempt_id: str, outcome: str, *, routing: bool) -> dict:
    task_id = ensure_task(state, product["product_id"], attempt_id)
    return _event("item.result", product_context(product), task_id, attempt_id, outcome,
                  {"targetGroupId": None, "reasonCode": None,
                   "routingState": "pending" if routing else "none"})


def move_context(product: dict, attempt_id: str | None, task_id: str | None) -> dict:
    return {**product_context(product), "attemptId": attempt_id, "taskId": task_id}


def routing_event(context: dict, target: str | None, status: str, reason: str | None = None) -> dict:
    confirmed = status == "completed"
    return _event("item.routing", context, context.get("taskId"), context.get("attemptId"), status,
                  {"requestedTargetGroupId": target, "targetGroupId": target if confirmed else None,
                   "routingState": "confirmed" if confirmed else "conflict", "reasonCode": reason})


class ReportingOutbox:
    """Leases short database operations; network requests occur outside them."""

    def __init__(self, store):
        self.store = store

    def reserve(self, current: float | None = None, *, allow_snapshots: bool = False) -> dict | None:
        current = time.time() if current is None else current
        with self.store.transaction() as db:
            row = db.execute("SELECT o.sequence,o.event_id,o.payload,o.attempts, "
                             "json_extract(o.payload,'$.eventType') "
                             "FROM workflow_reporting_outbox AS o INDEXED BY workflow_reporting_order "
                             "WHERE o.status='pending' AND o.available_at<=? "
                             "AND (o.lease_until IS NULL OR o.lease_until<=?) "
                             "AND (COALESCE(json_extract(o.payload,'$.eventType'),'')!='group.snapshot' OR ("
                             "? AND EXISTS(SELECT 1 FROM workflow_reporting_snapshot_parts p WHERE p.event_id=o.event_id) "
                             "AND NOT EXISTS(SELECT 1 FROM workflow_reporting_snapshot_meta m "
                             "WHERE m.collection='product-groups' AND m.blocked_reason IS NOT NULL))) "
                             "AND (COALESCE(json_extract(o.payload,'$.eventType'),'')!='group.status' OR EXISTS ("
                             "SELECT 1 FROM workflow_reporting_group_events e JOIN workflow_reporting_group_state s "
                             "ON s.group_id=e.group_id AND s.actor_id=e.actor_id "
                             "WHERE e.event_id=o.event_id AND s.blocked_reason IS NULL "
                             "AND e.group_id=json_extract(o.payload,'$.group.id') "
                             "AND e.actor_id=json_extract(o.payload,'$.actor.id') "
                             "AND e.state_sequence=json_extract(o.payload,'$.detail.stateSequence') "
                             "AND s.state_sequence>=e.state_sequence AND e.state_sequence=s.delivered_sequence+1)) "
                             "ORDER BY o.sequence LIMIT 1", (current, current, allow_snapshots)).fetchone()
            if row is None:
                return None
            lease = str(uuid4())
            db.execute("UPDATE workflow_reporting_outbox SET lease_id=?,lease_until=? WHERE sequence=?",
                       (lease, current + 30, row[0]))
            return {"sequence": row[0], "eventId": row[1], "payload": row[2], "attempts": row[3],
                    "snapshot": row[4] == "group.snapshot", "group_status": row[4] == "group.status", "lease": lease}

    def finish(self, entry: dict, *, accepted_at: str | None = None, error: str | None = None,
               current: float | None = None) -> bool:
        current = time.time() if current is None else current
        with self.store.transaction() as db:
            if accepted_at is not None:
                changed = db.execute("UPDATE workflow_reporting_outbox SET status='sent',accepted_at=?, "
                    "lease_id=NULL,lease_until=NULL,last_error=NULL WHERE sequence=? AND status='pending' AND lease_id=?",
                    (accepted_at, entry["sequence"], entry["lease"]))
                if changed.rowcount and entry.get("group_status"):
                    cursor = db.execute("UPDATE workflow_reporting_group_state SET delivered_sequence=("
                        "SELECT state_sequence FROM workflow_reporting_group_events WHERE event_id=?) "
                        "WHERE (group_id,actor_id)=(SELECT group_id,actor_id FROM workflow_reporting_group_events "
                        "WHERE event_id=?) AND blocked_reason IS NULL AND delivered_sequence=("
                        "SELECT state_sequence-1 FROM workflow_reporting_group_events WHERE event_id=?)",
                        (entry["eventId"], entry["eventId"], entry["eventId"]))
                    if cursor.rowcount != 1:
                        raise WorkflowStoreUnavailable()
            else:
                delay = min(300, 2 ** min(entry["attempts"] + 1, 8))
                changed = db.execute("UPDATE workflow_reporting_outbox SET attempts=attempts+1,available_at=?, "
                    "lease_id=NULL,lease_until=NULL,last_error=? WHERE sequence=? AND status='pending' AND lease_id=?",
                    (current + delay, error or "unavailable", entry["sequence"], entry["lease"]))
                if changed.rowcount and entry.get("snapshot") and error == "conflict":
                    db.execute("INSERT INTO workflow_reporting_snapshot_meta "
                               "(collection,sequence,last_sample_at,blocked_reason) VALUES('product-groups',0,0,'conflict') "
                               "ON CONFLICT(collection) DO UPDATE SET blocked_reason='conflict'")
                if changed.rowcount and entry.get("group_status") and error == "conflict":
                    db.execute("UPDATE workflow_reporting_group_state SET blocked_reason='conflict' "
                               "WHERE (group_id,actor_id)=(SELECT group_id,actor_id FROM "
                               "workflow_reporting_group_events WHERE event_id=?)", (entry["eventId"],))
            return changed.rowcount == 1

    def block_snapshots(self, reason: str) -> None:
        if reason not in {"conflict", "reconcile_required", "scope_unverified"}:
            raise ValueError("invalid snapshot block")
        with self.store.transaction() as db:
            db.execute("INSERT INTO workflow_reporting_snapshot_meta "
                       "(collection,sequence,last_sample_at,blocked_reason) VALUES('product-groups',0,0,?) "
                       "ON CONFLICT(collection) DO UPDATE SET blocked_reason=CASE "
                       "WHEN blocked_reason='conflict' THEN 'conflict' ELSE excluded.blocked_reason END", (reason,))


class ReportingClient:
    def __init__(self, settings, *, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.client = httpx.Client(timeout=4.0, verify=True, follow_redirects=False,
                                   trust_env=False, transport=transport)

    def close(self):
        self.client.close()

    def _connection(self) -> tuple[str, str]:
        base = self.settings.reporting_base_url or ""
        try:
            parsed = urlsplit(base)
            _ = parsed.port
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.path not in ("", "/")
                    or parsed.query or parsed.fragment or not self.settings.reporting_token_file):
                raise ValueError()
            with Path(self.settings.reporting_token_file).open("r", encoding="utf-8") as file:
                token = file.read(2049).strip()
            if not token or len(token) > 2048 or any(char.isspace() or ord(char) < 33 for char in token):
                raise ValueError()
            return base.rstrip("/"), token
        except (OSError, UnicodeError, ValueError):
            raise ValueError("reporting_configuration") from None

    def send(self, entry: dict) -> tuple[str | None, str | None]:
        try:
            base, token = self._connection()
            with self.client.stream("POST", base + _ENDPOINT, content=entry["payload"].encode("utf-8"),
                                    headers={"Authorization": f"Bearer {token}",
                                             "Content-Type": "application/json"}) as response:
                if response.status_code not in (200, 201):
                    return None, "conflict" if response.status_code == 409 else "receiver_unavailable"
                chunks = bytearray()
                for chunk in response.iter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > 4096:
                        return None, "invalid_receipt"
                receipt = json.loads(chunks)
                accepted = receipt.get("acceptedAt") if isinstance(receipt, dict) else None
                if (not isinstance(receipt, dict) or receipt.get("eventId") != entry["eventId"]
                        or type(receipt.get("duplicate")) is not bool
                        or receipt["duplicate"] != (response.status_code == 200)
                        or not isinstance(accepted, str)):
                    return None, "invalid_receipt"
                parsed = datetime.fromisoformat(accepted.replace("Z", "+00:00"))
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    return None, "invalid_receipt"
                return accepted, None
        except (OSError, UnicodeError, ValueError, TypeError, httpx.HTTPError):
            return None, "receiver_unavailable"

    def lookup(self, path: str, *, missing_ok: bool = False) -> dict | None:
        """Read reporting metadata without exposing response bodies or credentials."""
        try:
            base, token = self._connection()
            with self.client.stream("GET", base + path,
                                    params={"source": "product-library", "collection": "product-groups"},
                                    headers={"Authorization": f"Bearer {token}"}) as response:
                if response.status_code == 404 and missing_ok:
                    return None
                if response.status_code != 200:
                    raise ReportingLookupError("receiver_unavailable")
                chunks = bytearray()
                for chunk in response.iter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > 2 * 1024 * 1024:
                        raise ReportingLookupError("invalid_receipt")
                payload = json.loads(chunks)
                if not isinstance(payload, dict):
                    raise ReportingLookupError("invalid_receipt")
                return payload
        except (OSError, UnicodeError, ValueError, TypeError, httpx.HTTPError):
            raise ReportingLookupError("receiver_unavailable") from None


class ReportingDispatcher:
    """Small in-process sender; it never performs network IO in a workflow transaction."""

    def __init__(self, store, settings, *, transport: httpx.BaseTransport | None = None):
        self.outbox = ReportingOutbox(store)
        self.client = ReportingClient(settings, transport=transport)
        self.stop_event = Event()
        self.snapshot_ready = Event()
        self.thread = Thread(target=self.run, name="product-workflow-reporting", daemon=True)
        self.consecutive_errors = 0

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)
        self.client.close()

    def deliver_once(self) -> bool:
        entry = self.outbox.reserve(allow_snapshots=self.snapshot_ready.is_set())
        if entry is None:
            return False
        accepted, error = self.client.send(entry)
        self.outbox.finish(entry, accepted_at=accepted, error=error)
        if error:
            if entry["snapshot"] and error == "conflict":
                self.snapshot_ready.clear()
            log.warning("商品处理汇总暂未送达，将自动重试（%s）", error)
            self.consecutive_errors += 1
        else:
            self.consecutive_errors = 0
        return True

    def run(self):
        while not self.stop_event.is_set():
            try:
                if not self.deliver_once():
                    self.stop_event.wait(3)
                elif self.consecutive_errors:
                    self.stop_event.wait(min(60, 2 ** min(self.consecutive_errors, 6)))
            except WorkflowStoreUnavailable:
                log.warning("商品处理状态库暂不可用，汇总稍后重试")
                self.stop_event.wait(5)
            except Exception:
                # Do not log exception details, which could contain credentials.
                log.warning("商品处理汇总暂不可用，将稍后重试")
                self.stop_event.wait(5)
