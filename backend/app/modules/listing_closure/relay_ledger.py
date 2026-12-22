"""Ledger-only evidence for new relay-originated plans. No closure or move mutations."""
from datetime import datetime

from .schemas import Evidence, Receipt
from .store import ClosureError, digest


def dispatch(r):
    return (r.libraryBase, r.batchId, r.attemptId, r.attempt, r.taskId, r.workerId, r.groupId,
            r.productId, r.expectedProductVersion, r.jstShopId, r.saleType)


def trace_matches(r, page, start):
    if not isinstance(page, dict) or page.get("next") is not None or len(page.get("items", [])) != 1:
        return False
    trace = page["items"][0]
    expected = dict(source="remote", receiptId=r.receiptId, workerId=r.workerId, listingTaskId=r.taskId,
                    libraryBase=r.libraryBase, jstShopId=r.jstShopId, productId=r.productId,
                    groupId=str(r.groupId), productVersion=r.expectedProductVersion, saleType=r.saleType,
                    outcome="failed" if r.outcome == "attribute_failed" else r.outcome)
    if not isinstance(trace, dict) or any(trace.get(k) != v for k,v in expected.items()):
        return False
    # A newly confirmed platform identifier can belong to a much older submission.
    for value in (trace.get("observedAt"), trace.get("submittedAt") or trace.get("observedAt")):
        when = datetime.fromisoformat(value)
        if when.tzinfo is None or when.timestamp() < start:
            return False
    if r.revision == 3:
        return (r.platform is not None and trace.get("status") == "vendor_success"
                and Evidence.model_validate(trace.get("platform")) == r.platform)
    if r.outcome == "pending" and r.saleType == 0 and r.revision == 2:
        return trace.get("status") == "vendor_success" and trace.get("revision") == r.revision
    status = {"warehouse_saved":"vendor_success", "draft_saved":"vendor_success", "failed":"failed",
              "attribute_failed":"failed", "pending":"unconfirmed"}.get(r.outcome)
    return bool(status and trace.get("status") == status and trace.get("revision") == r.revision)


def next_direct(consumer, prefix, authority, library, after):
    """The authority-scoped feed contains the original remote target. Independently
    check the worker receipt before accepting that evidence. No invented attempt IDs.
    """
    settings = consumer.settings
    floor, start = settings.listing_ledger_relay_after, settings.listing_ledger_start_at
    if floor is None or not start:
        return None, 0
    with consumer.service.store.transaction() as db:
        # Walk the feed in bounded chunks. Even a refused row cannot starve the next one.
        entries = db.execute("""SELECT e.cursor, e.payload, e.event_hash, c.cursor AS acknowledged
            FROM closure_events e LEFT JOIN closure_cursors c ON c.source=?||e.attempt_id
            WHERE e.source=? AND e.cursor>? AND e.applied=0
            AND NOT EXISTS (SELECT 1 FROM closure_attempts a WHERE a.attempt_id=e.attempt_id)
            ORDER BY e.cursor LIMIT 100""", (prefix,authority,max(floor,after))).fetchall()
        for entry in entries:
            r = Receipt.model_validate_json(entry["payload"])
            if entry["acknowledged"] is not None and entry["acknowledged"] > r.revision:
                continue
            if (not r.receiptId or r.libraryBase != library or r.productVersion != r.expectedProductVersion
                    or int(r.cursor) != entry["cursor"] or digest(r.model_dump(mode="json")) != entry["event_hash"]
                    or db.execute("SELECT 1 FROM closure_batches WHERE batch_id=?", (str(r.batchId),)).fetchone()):
                continue
            # An older observation of this attempt fences out late corrections to historical work.
            events = db.execute("""SELECT cursor,payload FROM closure_events
                WHERE applied=0 AND attempt_id=? AND source=? ORDER BY cursor LIMIT 5""",
                (str(r.attemptId),authority)).fetchall()
            if not events or events[0]["cursor"] <= floor or events[-1]["cursor"] != entry["cursor"]:
                continue
            history = [Receipt.model_validate_json(row["payload"]) for row in events]
            if (len(history)>4 or any(dispatch(h) != dispatch(r) or h.observedAt.timestamp()<start for h in history)
                    or any(a.revision >= b.revision for a,b in zip(history,history[1:]))):
                continue
            return (r, int(history[0].observedAt.timestamp())), entry["cursor"]
    return None, entries[-1]["cursor"] if len(entries) == 100 else 0


def read_direct(consumer, r):
    relay, library, token, _, _ = consumer._connection()
    page = consumer._get(relay, token, "trace/receipts", {"receiptId":r.receiptId})
    if r.libraryBase != library or not trace_matches(r, page, consumer.settings.listing_ledger_start_at):
        raise ClosureError(409, "中转派单与执行回执不一致，暂不登记")
    return dict(attempt_id=str(r.attemptId), product_id=r.productId, shop_id=r.jstShopId,
                group_id=str(r.groupId), sale_type=r.saleType, revision=r.revision)
