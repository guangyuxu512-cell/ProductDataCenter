"""Listing diagnostics are separate from the product and Douyin precheck state."""
from datetime import datetime, timedelta, timezone
import hashlib
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text

from app.core.config import get_settings
from app.core.database.session import get_database_engine
from app.core.security.access import require_api_access, require_permission
from app.core.security.scoped_tokens import Principal
from app.modules.products.queries import group_scope_sql
from app.modules.products.schemas import ProductIds
from .listing_readiness import ListingReports, ListingReadinessStore, ListingStoreUnavailable


router = APIRouter(prefix="/api/v1/listing-readiness", tags=["listing-readiness"],
                   dependencies=[Depends(require_api_access)])
Actor = Annotated[Principal, Depends(require_api_access)]


def _versions(product_ids: list[str], groups) -> dict[str, dict]:
    if not product_ids:
        return {}
    scope, params = group_scope_sql(groups, "p")
    with get_database_engine().connect() as conn:
        rows = conn.execute(text("SELECT p.product_id, p.uu_json::text AS package, "
            "p.group_id::text AS group_id FROM products p "
            "WHERE p.product_id=ANY(CAST(:ids AS text[]))" + scope),
            {"ids": product_ids, **params}).mappings().all()
    return {row["product_id"]: {"version": hashlib.sha256(row["package"].encode("utf-8")).hexdigest(),
                                 "groupId": row["group_id"]}
            for row in rows if row["package"] is not None}


def _store():
    return ListingReadinessStore(get_settings().configured_listing_readiness())


@router.post("/reports", dependencies=[Depends(require_permission("product.update"))])
def record_reports(body: ListingReports, principal: Actor):
    ids = list(dict.fromkeys(report.productId for report in body.reports))
    current = _versions(ids, principal.groups)
    now = datetime.now(timezone.utc)
    accepted, stale, unavailable, adjusted = [], [], [], []
    for report in body.reports:
        item = current.get(report.productId)
        if item is None:
            unavailable.append(report.productId)
        elif item["version"] != report.version or item["groupId"] != report.groupId:
            stale.append(report.productId)
        else:
            bad_clock = report.observedAt > now + timedelta(minutes=5)
            if bad_clock:
                adjusted.append(report.productId)
            accepted.append(report.model_copy(update={"observedAt": now if bad_clock else report.observedAt,
                                                       "clockAdjusted": bad_clock}))
    try:
        saved = _store().save(accepted) if accepted else 0
    except ListingStoreUnavailable:
        raise HTTPException(503, "上架问题记录暂不可用") from None
    return {"saved": saved, "stale": sorted(set(stale)), "unavailable": sorted(set(unavailable)),
            "clockAdjusted": sorted(set(adjusted))}


@router.post("/query", dependencies=[Depends(require_permission("product.read"))])
def query_reports(body: ProductIds, principal: Actor):
    current = _versions(body.productIds, principal.groups)
    try:
        reports = _store().read(list(current))
    except ListingStoreUnavailable:
        raise HTTPException(503, "上架问题记录暂不可用") from None
    for report in reports:
        item = current[report["productId"]]
        # The listing tool can reuse a passed product check after a group move,
        # but not after a product change or an unreliable device clock. Keep
        # the existing stale flag for older clients and expose that distinction.
        report["productVersionCurrent"] = (report["version"] == item["version"]
                                           and report.get("clockAdjusted") is not True)
        report["stale"] = not report["productVersionCurrent"] or report["groupId"] != item["groupId"]
    return {"reports": reports}
