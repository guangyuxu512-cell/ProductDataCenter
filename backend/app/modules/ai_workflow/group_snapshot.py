"""Read a complete group catalogue without locking products or group writes."""
from __future__ import annotations

import json
import logging
from datetime import datetime
from threading import Event, Thread
import time
from uuid import UUID, uuid4

from sqlalchemy import text

from .reporting import ReportingLookupError, ReportingOutbox, _event, _safe_text
from .store import WorkflowStoreUnavailable

_COLLECTION = "product-groups"
_SAMPLER_LOCK = 7_356_141_906_074_211
_DETAIL_LIMIT = 16 * 1024
_MAX_PARTS = 10_000
_MAX_SEQUENCE = 2**63 - 2
log = logging.getLogger(__name__)


class SnapshotUnavailable(Exception):
    pass


def _block(store, reason: str) -> None:
    hard = {"unresolved_conflict", "snapshot_identity_conflict", "snapshot_part_conflict",
            "receiver_behind", "local_snapshot_incomplete", "local_history_missing"}
    try:
        ReportingOutbox(store).block_snapshots("conflict" if reason in hard else
            "scope_unverified" if reason == "scope_unverified" else "reconcile_required")
    except Exception:
        # The local state store itself may be unavailable; never expose its
        # exception or pretend that snapshot delivery is safe.
        pass


def _check_scope(conn) -> None:
    permissions = conn.execute(text("SELECT c.relname,c.relrowsecurity, "
        "has_table_privilege(current_user,c.oid,'SELECT') FROM pg_class c "
        "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' "
        "AND c.relname IN ('products','product_groups')")).all()
    if len(permissions) != 2 or any(rls or not allowed for _, rls, allowed in permissions):
        raise SnapshotUnavailable("scope_unverified")


def _uuid(value) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError()
        return str(UUID(value))
    except ValueError:
        raise SnapshotUnavailable("invalid_watermark") from None


def _time(value) -> datetime:
    try:
        if not isinstance(value, str):
            raise ValueError()
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError()
        return result
    except ValueError:
        raise SnapshotUnavailable("invalid_watermark") from None


def _sequence(value, *, nullable: bool = False) -> int | None:
    if value is None and nullable:
        return None
    if type(value) is not int or not 1 <= value <= _MAX_SEQUENCE:
        raise SnapshotUnavailable("invalid_watermark")
    return value


def _watermark(value: dict) -> tuple[int, str | None, int | None, str | None]:
    if value.get("source") != "product-library" or value.get("collection") != _COLLECTION:
        raise SnapshotUnavailable("invalid_watermark")
    maximum = _sequence(value.get("maxSnapshotSequence"), nullable=True)
    current = _sequence(value.get("currentSnapshotSequence"), nullable=True)
    max_id = value.get("maxSnapshotId")
    current_id = value.get("currentSnapshotId")
    if (maximum is None) != (max_id is None) or (current is None) != (current_id is None):
        raise SnapshotUnavailable("invalid_watermark")
    if maximum is not None:
        max_id = _uuid(max_id)
    if current is not None:
        current_id = _uuid(current_id)
        if maximum is None or current > maximum or (current == maximum and current_id != max_id):
            raise SnapshotUnavailable("invalid_watermark")
    return maximum or 0, max_id, current, current_id


def _remote_parts(value: dict, sequence: int) -> tuple[str, datetime, int, dict[int, str]]:
    if (value.get("source") != "product-library" or value.get("collection") != _COLLECTION
            or _sequence(value.get("snapshotSequence")) != sequence):
        raise SnapshotUnavailable("invalid_watermark")
    snapshot_id = _uuid(value.get("snapshotId"))
    occurred = _time(value.get("occurredAt"))
    count = value.get("partCount")
    groups = value.get("groupCount")
    received = value.get("receivedParts")
    if (type(count) is not int or not 1 <= count <= _MAX_PARTS or type(groups) is not int or groups < 0
            or type(value.get("completed")) is not bool or not isinstance(received, list) or len(received) > count):
        raise SnapshotUnavailable("invalid_watermark")
    parts = {}
    for item in received:
        if not isinstance(item, dict) or type(item.get("partIndex")) is not int or not 0 <= item["partIndex"] < count:
            raise SnapshotUnavailable("invalid_watermark")
        if item["partIndex"] in parts:
            raise SnapshotUnavailable("invalid_watermark")
        parts[item["partIndex"]] = _uuid(item.get("eventId"))
    if value["completed"] and len(parts) != count:
        raise SnapshotUnavailable("invalid_watermark")
    return snapshot_id, occurred, count, parts


def _detail(snapshot_id: str, sequence: int, part_index: int, part_count: int, groups: list[dict]) -> dict:
    return {"snapshotId": snapshot_id, "snapshotSequence": sequence, "partIndex": part_index,
            "partCount": part_count, "groups": groups}


def _detail_size(value: dict) -> int:
    # Outbox serialization uses the same escaping, so this also bounds the
    # actual UTF-8 bytes on the wire, not just the unescaped Python string.
    return len(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


def _parts(snapshot_id: str, groups: list[dict]) -> list[list[dict]]:
    result: list[list[dict]] = []
    current: list[dict] = []
    # Conservative worst-case number lengths; final fields can only be shorter.
    for group in groups:
        candidate = current + [group]
        if len(candidate) > 50 or _detail_size(_detail(snapshot_id, _MAX_SEQUENCE, _MAX_SEQUENCE,
                                                        _MAX_SEQUENCE, candidate)) > _DETAIL_LIMIT:
            if not current:
                raise SnapshotUnavailable("group_too_large")
            result.append(current)
            if len(result) >= _MAX_PARTS:
                raise SnapshotUnavailable("too_many_snapshot_parts")
            current = [group]
        else:
            current = candidate
    if current or not result:
        result.append(current)
    return result


class GroupSnapshot:
    def __init__(self, engine, store):
        self.engine = engine
        self.store = store

    def capture(self, *, remote_watermark: int = 0, interval: float = 300, current: float | None = None) -> dict | None:
        if not self.store.reporting_enabled or type(remote_watermark) is not int or not 0 <= remote_watermark <= _MAX_SEQUENCE:
            raise SnapshotUnavailable("not_ready")
        current = time.time() if current is None else current
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                locked, observed = conn.execute(text("SELECT pg_try_advisory_xact_lock(:key), transaction_timestamp()"),
                                                {"key": _SAMPLER_LOCK}).one()
                if not locked:
                    return None
                _check_scope(conn)
                with self.store.transaction() as db:
                    previous = db.execute("SELECT sequence,last_sample_at,blocked_reason FROM workflow_reporting_snapshot_meta "
                                          "WHERE collection=?", (_COLLECTION,)).fetchone()
                    if previous and previous[2] is not None:
                        raise SnapshotUnavailable("snapshots_blocked")
                    if previous and current >= previous[1] and current - previous[1] < interval:
                        return None
                rows = conn.execute(text("SELECT g.group_id::text AS group_id,g.group_name, "
                    "count(p.product_id) AS product_count FROM product_groups g "
                    "LEFT JOIN products p ON p.group_id=g.group_id GROUP BY g.group_id "
                    "ORDER BY g.group_id")).mappings().all()
                groups = [{"id": row["group_id"], "name": _safe_text(row["group_name"], limit=80),
                           "productCount": int(row["product_count"])} for row in rows]
                snapshot_id = str(uuid4())
                chunks = _parts(snapshot_id, groups)
                observed_at = observed.isoformat(timespec="microseconds")
                with self.store.transaction() as db:
                    previous = db.execute("SELECT sequence,blocked_reason FROM workflow_reporting_snapshot_meta WHERE collection=?",
                                          (_COLLECTION,)).fetchone()
                    if previous and previous[1] is not None:
                        raise SnapshotUnavailable("snapshots_blocked")
                    local_max = db.execute("SELECT coalesce(max(snapshot_sequence),0) "
                                           "FROM workflow_reporting_snapshots").fetchone()[0]
                    sequence = max(previous[0] if previous else 0, local_max, remote_watermark) + 1
                    if sequence > _MAX_SEQUENCE:
                        raise SnapshotUnavailable("sequence_exhausted")
                    db.execute("INSERT INTO workflow_reporting_snapshots VALUES(?,?,?,?)",
                               (snapshot_id, sequence, observed_at, len(chunks)))
                    context = {"subject": {"type": "group_collection", "id": _COLLECTION}, "group": None}
                    for index, chunk in enumerate(chunks):
                        detail = _detail(snapshot_id, sequence, index, len(chunks), chunk)
                        if _detail_size(detail) > _DETAIL_LIMIT:
                            raise SnapshotUnavailable("part_too_large")
                        event = _event("group.snapshot", context, None, None, "observed", detail)
                        event["occurredAt"] = observed_at
                        self.store.enqueue_locked(db, event)
                        db.execute("INSERT INTO workflow_reporting_snapshot_parts VALUES(?,?,?)",
                                   (event["eventId"], sequence, index))
                    db.execute("INSERT INTO workflow_reporting_snapshot_meta(collection,sequence,last_sample_at) VALUES(?,?,?) "
                               "ON CONFLICT(collection) DO UPDATE SET sequence=excluded.sequence, "
                               "last_sample_at=excluded.last_sample_at", (_COLLECTION, sequence, current))
                return {"snapshotId": snapshot_id, "snapshotSequence": sequence,
                        "partCount": len(chunks), "groupCount": len(groups), "occurredAt": observed_at}


class SnapshotReconciler:
    """Verify remote high water and pending fragments before publishing snapshots."""

    def __init__(self, engine, store, client):
        self.engine = engine
        self.store = store
        self.client = client

    def reconcile(self, *, stop_event: Event | None = None) -> int:
        try:
            return self._reconcile(stop_event=stop_event)
        except SnapshotUnavailable as error:
            _block(self.store, str(error))
            raise
        except Exception:
            _block(self.store, "reconcile_required")
            raise

    def _reconcile(self, *, stop_event: Event | None = None) -> int:
        # A restricted role or RLS must not turn an incomplete catalogue into
        # an apparently authoritative empty snapshot.
        with self.engine.connect() as conn:
            _check_scope(conn)
        maximum, max_id, current, current_id = _watermark(
            self.client.lookup("/api/v1/reporting/group-collections/watermark"))
        # Initialize the private tables first; take a consistent, read-only
        # SQLite snapshot and release it before any network request.
        with self.store.transaction():
            pass
        db = self.store._open(False)
        try:
            db.execute("BEGIN")
            block = db.execute("SELECT blocked_reason,sequence FROM workflow_reporting_snapshot_meta WHERE collection=?",
                               (_COLLECTION,)).fetchone()
            if block and block[0] == "conflict":
                raise SnapshotUnavailable("unresolved_conflict")
            count, first, local_max = db.execute("SELECT count(*),min(snapshot_sequence), "
                "coalesce(max(snapshot_sequence),0) FROM workflow_reporting_snapshots").fetchone()
            local_sequence = block[1] if block else 0
            # A fresh installation and an older restored backup are
            # indistinguishable if the receiver knows a newer snapshot. Never
            # move the local watermark over data that is no longer present.
            if (local_sequence != local_max or count != local_max or (count and first != 1)
                    or maximum > local_max):
                raise SnapshotUnavailable("local_history_missing")
            selected = db.execute("SELECT s.snapshot_sequence,s.snapshot_id,s.occurred_at,s.part_count "
                "FROM workflow_reporting_snapshots s WHERE s.snapshot_sequence>=? OR s.snapshot_sequence=? OR EXISTS ("
                "SELECT 1 FROM workflow_reporting_snapshot_parts p JOIN workflow_reporting_outbox o "
                "ON o.event_id=p.event_id WHERE p.snapshot_sequence=s.snapshot_sequence AND o.status='pending') "
                "ORDER BY s.snapshot_sequence", (maximum, current or 0)).fetchall()
            selected_sequences = {row[0] for row in selected}
            if any(sequence not in selected_sequences for sequence in (maximum, current) if sequence):
                raise SnapshotUnavailable("local_history_missing")
            local = []
            for sequence, snapshot_id, occurred, count in selected:
                parts = db.execute("SELECT p.part_index,p.event_id,o.status,o.last_error "
                    "FROM workflow_reporting_snapshot_parts p JOIN workflow_reporting_outbox o "
                    "ON o.event_id=p.event_id WHERE p.snapshot_sequence=? ORDER BY p.part_index", (sequence,)).fetchall()
                local.append((sequence, snapshot_id, occurred, count, parts))
        finally:
            db.close()
        for sequence, snapshot_id, occurred, count, parts in local:
            if stop_event is not None and stop_event.is_set():
                raise SnapshotUnavailable("stopping")
            if len(parts) != count or [row[0] for row in parts] != list(range(count)):
                raise SnapshotUnavailable("local_snapshot_incomplete")
            if any(status not in {"pending", "sent"} or (status == "pending" and error == "conflict")
                   for _, _, status, error in parts):
                raise SnapshotUnavailable("unresolved_conflict")
            if sequence == maximum and max_id is not None and snapshot_id != max_id:
                raise SnapshotUnavailable("snapshot_identity_conflict")
            if sequence == current and current_id is not None and snapshot_id != current_id:
                raise SnapshotUnavailable("snapshot_identity_conflict")
            if sequence > maximum:
                if any(status == "sent" for _, _, status, _ in parts):
                    raise SnapshotUnavailable("receiver_behind")
                continue
            remote = self.client.lookup(f"/api/v1/reporting/group-collections/snapshots/{sequence}", missing_ok=True)
            if remote is None:
                if sequence in {maximum, current} or any(status == "sent" for _, _, status, _ in parts):
                    raise SnapshotUnavailable("receiver_behind")
                continue
            remote_id, remote_time, remote_count, received = _remote_parts(remote, sequence)
            if remote_id != snapshot_id or remote_time != _time(occurred) or remote_count != count:
                raise SnapshotUnavailable("snapshot_identity_conflict")
            for index, event_id, status, _ in parts:
                if index in received and received[index] != event_id:
                    raise SnapshotUnavailable("snapshot_part_conflict")
                if status == "sent" and index not in received:
                    raise SnapshotUnavailable("receiver_behind")
        with self.store.transaction() as db:
            block = db.execute("SELECT blocked_reason FROM workflow_reporting_snapshot_meta WHERE collection=?",
                               (_COLLECTION,)).fetchone()
            if block and block[0] == "conflict":
                raise SnapshotUnavailable("unresolved_conflict")
            db.execute("INSERT INTO workflow_reporting_snapshot_meta(collection,sequence,last_sample_at) VALUES(?,?,0) "
                       "ON CONFLICT(collection) DO UPDATE SET sequence=max(sequence,excluded.sequence),blocked_reason=NULL",
                       (_COLLECTION, maximum))
        return maximum


class SnapshotCoordinator:
    """Independently reconciles and periodically captures group snapshots."""

    def __init__(self, engine, store, client, ready: Event, *, interval: float = 300):
        self.sampler = GroupSnapshot(engine, store)
        self.reconciler = SnapshotReconciler(engine, store, client)
        self.store = store
        self.ready = ready
        self.interval = interval
        self.stop_event = Event()
        self.thread = Thread(target=self.run, name="product-group-snapshot", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)

    def run(self):
        watermark = 0
        next_sample = 0.0
        while not self.stop_event.is_set():
            try:
                if not self.ready.is_set():
                    watermark = self.reconciler.reconcile(stop_event=self.stop_event)
                    self.ready.set()
                if time.monotonic() >= next_sample:
                    self.sampler.capture(remote_watermark=watermark, interval=self.interval)
                    next_sample = time.monotonic() + self.interval
                self.stop_event.wait(5)
            except (SnapshotUnavailable, ReportingLookupError, WorkflowStoreUnavailable) as error:
                self.ready.clear()
                _block(self.store, str(error))
                log.warning("商品分组快照未能安全对齐，将稍后重试")
                self.stop_event.wait(30)
            except Exception:
                # Database and network errors are not allowed to stop business.
                self.ready.clear()
                _block(self.store, "reconcile_required")
                log.warning("商品分组快照暂不可用，将稍后重试")
                self.stop_event.wait(30)
