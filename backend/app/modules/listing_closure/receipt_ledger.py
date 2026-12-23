"""Read the worker feed, not just planned batches. This module has no business writer."""
from datetime import datetime
from hashlib import sha256
import logging
from time import time
from uuid import UUID

from .identities import LINKS, OUTCOMES, PLATFORM
from .schemas import Evidence
from .store import ClosureError, digest

log = logging.getLogger(__name__)


def epoch(value):
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("timestamp without time zone")
    return int(value.timestamp())


def observation(row, source, since):
    started = epoch(row["submittedAt"] or row["observedAt"])
    if started < since:
        return None
    mode = row["saleType"]
    if type(mode) is not int or mode not in (0, 1, 2):
        raise ValueError("sale type")
    key = "\0".join(row[k] for k in ("executionId","libraryBase","jstShopId","productId"))
    if sha256(key.encode()).hexdigest() != row["receiptId"]:
        raise ValueError("execution mismatch")
    if row["status"] == "vendor_success" and not row["submittedAt"]:
        raise ValueError("unproven submission")
    proof = Evidence.model_validate(row["platform"]) if row["platform"] else None
    links = LINKS.validate_python(row["skuLinks"])
    if proof and (proof.platformShopId != row["verifiedShopId"] or proof.platformProductId != row["vendorProductId"]
                  or proof.platformState != PLATFORM[mode] or proof.confirmedAt.timestamp() < started):
        raise ValueError("platform mismatch")
    if links and not proof:
        raise ValueError("missing SKU proof")
    # A worker may have failed preflight before capturing a product version.
    expected = row["expectedVersion"]
    matched = (not expected or row["productVersion"] == expected) and (
        row["status"] != "vendor_success" or bool(row["productVersion"]))
    body = dict(source=source, receiptId=row["receiptId"], attemptId=str(UUID(row["attemptId"])),
        workerId=row["workerId"], groupId=str(UUID(row["groupId"])), objectId=row["productId"],
        shopId=row["jstShopId"], goal=OUTCOMES[mode], status=row["status"], startedAt=started,
        observedAt=epoch(row["observedAt"]), versionMatched=matched, vendorProductId=row["vendorProductId"] or None,
        verifiedShopId=row["verifiedShopId"], confirmedAt=int(proof.confirmedAt.timestamp()) if proof else None,
        skuCount=row["skuCount"], skuLinks=[x.model_dump(exclude={"evidenceRef"}) for x in links],
        evidenceSha256=digest(row))
    return dict(body, eventId=digest(body))


def _send(consumer, request, row, previous):
    settings = consumer.settings
    data = observation(row, settings.listing_ledger_source, settings.listing_receipts_since)
    if not data:
        return 0, 0
    ack = request("POST", "/listing-receipts", json=data)
    tid = str(UUID(ack["taskId"]))
    item, = request("GET", "", params={"taskId": tid})["items"]
    expected = dict(taskId=tid, kind="listing", source=data["source"], objectId=data["objectId"],
                    shopId=data["shopId"], windowId=data["workerId"], receiptId=data["receiptId"])
    if (ack["receiptId"] != data["receiptId"] or item["sequence"] < ack["sequence"]
            or item["groupId"] != data["groupId"]
            or any(item.get(k) != v for k,v in expected.items())
            or item["state"] == "completed" and (item.get("outcome") != data["goal"]
                or data["status"] != "vendor_success" or not data["versionMatched"])
            or item["state"] == "failed" and data["status"] != "failed"
            or item["linkState"] in ("verified","partial") and item["platformProductId"] != data["vendorProductId"]
            or data["confirmedAt"] and item["linkState"] in ("verified","partial") and
               (item["platformShopId"] != data["verifiedShopId"] or item["platformProductId"] != data["vendorProductId"]
                or item["skuLinks"] != data["skuLinks"])):
        raise ClosureError(409, "逐店回读不一致")
    agent = getattr(consumer, "log_agent", None)
    if agent and item["sequence"] > previous:
        if agent.record("operation", "ledger.mirror", "warning" if item["state"] != "completed" else "info",
                        ledger_task_id=tid, task_id=row["listingTaskId"] or row["executionId"],
                        attempt_id=data["attemptId"], shop_id=data["shopId"], group_id=data["groupId"],
                        object_id=data["objectId"], object_type="product", reason=item.get("reason")) is False:
            raise ClosureError(503, "上架日志尚未入队")
    if item["linkState"] in ("verified","not_applicable"):
        return 0, item["sequence"]
    return (60 if item["state"] == "review" else 900), item["sequence"]


def mirror(shadow, request):
    consumer = shadow.consumer
    settings, store = consumer.settings, shadow.store
    floor, since = settings.listing_receipts_after, settings.listing_receipts_since
    if not since:
        raise ClosureError(503, "请先核定上架回执接入时间")
    relay, library, token, reader, _ = consumer._connection()
    key = "worker-ledger:" + digest([reader, settings.listing_ledger_base_url, settings.listing_ledger_source, floor, since])
    due = key + ":due:"
    now = int(time())

    def page(after, **filters):
        answer = consumer._get(relay, token, "trace/ledger", dict(libraryBase=library, after=after, **filters))
        rows = answer["items"]
        if not isinstance(rows, list) or len(rows)>16 or type(answer["more"]) is not bool or answer["more"] and not rows:
            raise ValueError("invalid page")
        for row in rows:
            if (row["libraryBase"] != library or type(row["cursor"]) is not int or row["cursor"] <= after
                    or filters and row["receiptId"] != filters["receiptId"]):
                raise ValueError("invalid cursor or scope")
            after = row["cursor"]
        return rows, answer["more"]

    def record(rid, row, pending=None, previous=0):
        try:
            if not row:
                raise ValueError("not visible")
            delay, seq = _send(consumer, request, row, previous)
        except Exception:
            log.warning("单件上架回执未确认，保留只读重查")
            delay, seq = 60, previous
        # Advance and retain a failed item's pointer in the same local transaction.
        with store.transaction() as db:
            if pending:
                db.execute("DELETE FROM closure_cursors WHERE source=?", (pending,))
            else:
                db.execute("""INSERT INTO closure_cursors VALUES(?,?) ON CONFLICT(source)
                              DO UPDATE SET cursor=max(cursor,excluded.cursor)""", (key,row["cursor"]))
            if delay:
                db.execute("INSERT OR REPLACE INTO closure_cursors VALUES(?,?)",
                           (f"{due}{now+delay:012d}:{rid}",seq))

    after = max(floor, int(store.cursor(key)))
    rows, more = page(after)
    for row in rows:
        record(row["receiptId"], row)
    with store.transaction() as db:
        pending = db.execute("""SELECT source,cursor FROM closure_cursors WHERE source>=? AND source<?
            ORDER BY source LIMIT 4""", (due,f"{due}{now+1:012d}:")).fetchall()
    for entry in pending:
        rid = entry["source"].rsplit(":",1)[-1]
        try:
            found, _ = page(floor, receiptId=rid)
        except (ClosureError, ValueError, KeyError, TypeError):
            # Reschedule this one without starving the other pending shops.
            found = []
        record(rid, found[0] if len(found)==1 else None, entry["source"], entry["cursor"])
    return more or len(pending)==4
