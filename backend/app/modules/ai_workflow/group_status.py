"""Explicit per-AI group status, durably queued without locking a group."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3

from sqlalchemy import text

from app.core.security.scoped_tokens import Principal
from .reporting import _SENSITIVE, _event, _safe_text
from .service import WorkflowError, _group_allowed
from .store import WorkflowStore, WorkflowStoreUnavailable


def validate_actor(value: str | None) -> str | None:
    """Accept a self-reported public identifier or name, never credential text."""
    if value is None:
        return None
    if (not value.strip() or value != value.strip() or _SENSITIVE.search(value)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("AI 标识或名称无效")
    return value


class GroupStatusService:
    def __init__(self, engine, store: WorkflowStore):
        self.engine = engine
        self.store = store

    @staticmethod
    def _existing(db, event_id: str, digest: str) -> dict | None:
        row = db.execute("SELECT request_digest,receipt FROM workflow_reporting_group_events WHERE event_id=?",
                         (event_id,)).fetchone()
        if row:
            if row[0] != digest:
                raise WorkflowError(409, "事件编号已用于其他状态")
            return json.loads(row[1])
        if db.execute("SELECT 1 FROM workflow_reporting_outbox WHERE event_id=?", (event_id,)).fetchone():
            raise WorkflowError(409, "事件编号已用于其他状态")
        return None

    def read(self, *, group_id: str, actor_id: str, principal: Principal) -> dict:
        _group_allowed(principal, group_id)
        db = self.store._open(False)
        if db is None:
            raise WorkflowError(404, "尚无分组状态")
        try:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='workflow_reporting_group_state'").fetchone():
                raise WorkflowError(404, "尚无分组状态")
            state = db.execute("SELECT state_sequence,delivered_sequence,blocked_reason "
                               "FROM workflow_reporting_group_state WHERE group_id=? AND actor_id=?",
                               (group_id, actor_id)).fetchone()
            if state is None:
                raise WorkflowError(404, "尚无分组状态")
            row = db.execute("SELECT e.receipt,o.status FROM workflow_reporting_group_events e "
                             "LEFT JOIN workflow_reporting_outbox o ON o.event_id=e.event_id "
                             "WHERE e.group_id=? AND e.actor_id=? AND e.state_sequence=?",
                             (group_id, actor_id, state[0])).fetchone()
            if (row is None or row[1] not in {"pending", "sent"} or not 0 <= state[1] <= state[0]
                    or (state[0] == state[1]) != (row[1] == "sent")):
                raise WorkflowStoreUnavailable()
            receipt = json.loads(row[0])
            expires = datetime.fromisoformat(receipt["leaseUntil"])
            return {**receipt, "deliveredSequence": state[1],
                    "delivery": "conflict" if state[2] else "delivered" if state[0] == state[1] else "pending",
                    "leaseState": "active" if expires > datetime.now(timezone.utc) else "unconfirmed"}
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            raise WorkflowStoreUnavailable() from None
        finally:
            db.close()

    def accept(self, *, event_id: str, group_id: str, actor_id: str, actor_name: str | None,
               status: str, ttl_seconds: int, principal: Principal) -> dict:
        _group_allowed(principal, group_id)
        body = {"groupId": group_id, "actorId": actor_id, "actorName": actor_name,
                "status": status, "ttlSeconds": ttl_seconds}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=True,
                                           separators=(",", ":")).encode("utf-8")).hexdigest()
        # A retry returns its original receipt even if the group was later
        # renamed or deleted. Group scope is checked before this lookup.
        with self.store.transaction() as db:
            previous = self._existing(db, event_id, digest)
            if previous is not None:
                return previous
        with self.engine.begin() as conn:
            row = conn.execute(text("SELECT group_name FROM product_groups "
                                    "WHERE group_id=CAST(:id AS uuid) FOR KEY SHARE"), {"id": group_id}).first()
            if not row:
                raise WorkflowError(404, "分组不存在")
            group_name = _safe_text(row[0], limit=80)
            with self.store.transaction() as db:
                # Concurrent callers may have committed this event while the
                # group existence check was in progress.
                previous = self._existing(db, event_id, digest)
                if previous is not None:
                    return previous
                state = db.execute("SELECT state_sequence,blocked_reason FROM workflow_reporting_group_state "
                                   "WHERE group_id=? AND actor_id=?", (group_id, actor_id)).fetchone()
                if state and state[1] is not None:
                    raise WorkflowError(409, "该 AI 的分组状态需要对账")
                sequence = (state[0] if state else 0) + 1
                if sequence > 2**63 - 1:
                    raise WorkflowError(409, "分组状态序号已用尽")
                current = datetime.now(timezone.utc)
                occurred = current.isoformat(timespec="microseconds")
                lease_until = (current + timedelta(seconds=ttl_seconds)).isoformat(timespec="microseconds")
                context = {"subject": {"type": "group", "id": group_id},
                           "group": {"id": group_id, "name": group_name}}
                event = _event("group.status", context, None, None, status,
                               {"stateSequence": sequence, "leaseUntil": lease_until})
                event.update(eventId=event_id, occurredAt=occurred, actor={"id": actor_id, "name": actor_name})
                receipt = {"eventId": event_id, "groupId": group_id, "actorId": actor_id, "status": status,
                           "stateSequence": sequence, "occurredAt": occurred, "leaseUntil": lease_until}
                db.execute("INSERT INTO workflow_reporting_group_state(group_id,actor_id,state_sequence) VALUES(?,?,?) "
                           "ON CONFLICT(group_id,actor_id) DO UPDATE SET state_sequence=excluded.state_sequence",
                           (group_id, actor_id, sequence))
                db.execute("INSERT INTO workflow_reporting_group_events VALUES(?,?,?,?,?,?)",
                           (event_id, group_id, actor_id, sequence, digest,
                            json.dumps(receipt, ensure_ascii=True, separators=(",", ":"))))
                self.store.enqueue_locked(db, event, force=True)
                return receipt
