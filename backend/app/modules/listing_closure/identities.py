"""Permanent shop/product/SKU links use the existing immutable closure attempt."""
import json
from datetime import datetime
from typing import Annotated

from pydantic import Field, TypeAdapter

from .schemas import Evidence, Receipt, StrictModel
from .store import ClosureError, encoded

SkuText = Annotated[str, Field(min_length=1, max_length=200)]


class SkuLink(StrictModel):
    librarySkuId: SkuText | None
    specIds: list[SkuText] = Field(min_length=1, max_length=3)
    platformSkuId: str = Field(pattern=r"^[1-9][0-9]{0,31}$")
    evidenceRef: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


LINKS = TypeAdapter(list[SkuLink])
OUTCOMES = ("published", "draft_saved", "warehouse_saved")
PLATFORM = ("online", "draft", "offline")


def confirmed(receipt):
    return (receipt.revision == 3 and receipt.platform is not None and receipt.receiptId is not None
            and receipt.submissionState == "submitted" and receipt.productVersion == receipt.expectedProductVersion
            and receipt.outcome == OUTCOMES[receipt.saleType]
            and receipt.platform.platformState == PLATFORM[receipt.saleType]
            and receipt.observedAt == receipt.platform.confirmedAt)


def _verified(receipt, page):
    if not isinstance(page, dict) or page.get("next") is not None or not isinstance(page.get("items"), list):
        raise ValueError()
    if not page["items"]:
        return None
    row, = page["items"]
    expected = {"workerId": receipt.workerId, "receiptId": receipt.receiptId, "listingTaskId": receipt.taskId,
                "libraryBase": receipt.libraryBase, "productId": receipt.productId, "jstShopId": receipt.jstShopId,
                "productVersion": receipt.productVersion, "groupId": str(receipt.groupId), "saleType": receipt.saleType,
                "status": "vendor_success", "outcome": receipt.outcome, "vendorProductId": receipt.platform.platformProductId}
    if (not isinstance(row, dict) or any(row.get(k) != v for k, v in expected.items())
            or Evidence.model_validate(row["platform"]) != receipt.platform
            or datetime.fromisoformat(row["submittedAt"].replace("Z", "+00:00")) > receipt.platform.confirmedAt):
        raise ValueError()
    if row["traceState"] == "partial":
        return None
    links = LINKS.validate_python(row["skuLinks"])
    if row["traceState"] != "verified" or type(row["skuCount"]) is not int or not links or len(links) != row["skuCount"]:
        raise ValueError()
    ids = [x.librarySkuId for x in links if x.librarySkuId]
    if (len(ids) != len(set(ids)) or len({x.platformSkuId for x in links}) != len(links)
            or len({tuple(x.specIds) for x in links}) != len(links)
            or any(len(x.specIds) != len(set(x.specIds)) for x in links)):
        raise ValueError()
    return [x.model_dump() for x in links]


def next_check(store, authority, library, after):
    # Round-robin through applied platform confirmations. Partial SKU sets may arrive later without a new revision.
    with store.transaction() as db:
        row = db.execute("""SELECT a.rowid AS pos,a.evidence,e.payload FROM closure_attempts a
            CROSS JOIN closure_batches b USING(batch_id)
            CROSS JOIN closure_events e ON e.source=? AND e.event_id=a.last_event_id AND e.attempt_id=a.attempt_id
            WHERE a.rowid>? AND b.library_base=? AND e.applied=1 AND a.revision=3
              AND a.evidence IS NOT NULL AND json_extract(a.evidence,'$.skuLinks') IS NULL
            ORDER BY a.rowid LIMIT 1""", (authority, after, library)).fetchone()
    return row


def attach(store, receipt, original, page):
    try:
        if not confirmed(receipt) or Evidence.model_validate_json(original) != receipt.platform:
            raise ValueError()
        links = _verified(receipt, page)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ClosureError(409, "逐店平台编号或 SKU 证据无法核对") from None
    if not links:
        return False
    value = encoded({**receipt.platform.model_dump(mode="json"), "skuLinks": links})
    with store.transaction() as db:
        key = (str(receipt.attemptId), receipt.eventId)
        changed = db.execute("""UPDATE closure_attempts SET evidence=?
            WHERE attempt_id=? AND last_event_id=? AND revision=3 AND evidence=?""", (value, *key, original))
        actual = db.execute("SELECT evidence FROM closure_attempts WHERE attempt_id=? AND last_event_id=?", key).fetchone()
        if not actual or actual[0] != value:
            raise ClosureError(409, "平台编号证据已变更")
        return bool(changed.rowcount)


def lookup(store, library, product_ids):
    if not library or not product_ids:
        return []
    marks = ",".join("?" for _ in product_ids)
    with store.transaction() as db:
        rows = db.execute(f"""SELECT a.evidence,e.payload FROM closure_attempts a
            JOIN closure_batches b USING(batch_id)
            JOIN closure_events e ON e.attempt_id=a.attempt_id AND e.event_id=a.last_event_id
            WHERE a.product_id IN ({marks}) AND b.library_base=? AND a.revision=3
              AND a.evidence IS NOT NULL AND e.applied=1 ORDER BY a.product_id,a.shop_id,a.rowid""",
                          (*product_ids, library)).fetchall()
    results = {}
    for row in rows:
        r = Receipt.model_validate_json(row["payload"])
        evidence = json.loads(row["evidence"])
        links = evidence.pop("skuLinks", None)
        if not confirmed(r) or r.libraryBase != library or r.productId not in product_ids or Evidence.model_validate(evidence) != r.platform:
            continue
        results[r.eventId] = {"batchId": str(r.batchId), "attemptId": str(r.attemptId), "productId": r.productId,
                              "productVersion": r.productVersion, "shopId": r.jstShopId, "platform": evidence,
                              "skuLinks": links or [], "skuVerified": bool(links), "receiptId": r.receiptId}
    return list(results.values())
