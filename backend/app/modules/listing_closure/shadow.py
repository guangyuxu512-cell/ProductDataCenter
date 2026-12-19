"""Opt-in mirror of already matched shop receipts. Never dispatch, move, retry or edit a product."""
import hashlib
import json
import logging
from pathlib import Path
from threading import Thread
from uuid import UUID

import httpx

from .consumer import _https_base
from .identities import OUTCOMES, confirmed
from .schemas import Receipt
from .store import ClosureError, digest

log = logging.getLogger(__name__)


def result(r):
    matched = r.productVersion == r.expectedProductVersion and bool(r.receiptId)
    goal = OUTCOMES[r.saleType]
    if (matched and r.outcome == goal and r.submissionState == "submitted"
            and (confirmed(r) or r.revision == 2 and r.saleType in (1, 2))):
        return dict(state="completed", resultType="executed", verified=True, outcome=goal)
    if (matched and r.revision >= 1 and r.outcome in ("attribute_failed", "failed")
            and r.submissionState != "unknown"):
        return dict(state="failed", resultType="executed", verified=True,
                    reason="missing_data" if r.outcome == "attribute_failed" else "rejected")
    return dict(state="review", reason="unconfirmed" if r.outcome != "not_submitted" else "rule")


class ListingShadow:
    def __init__(self, consumer):
        self.consumer = consumer
        self.store = consumer.service.store
        self.after = 0
        self.thread = Thread(target=self.run, name="listing-shadow", daemon=True)

    def _send(self, request, source, r, started):
        registration = dict(eventId=f"{source}.listing.{r.attemptId}", kind="listing", source=source,
                            objectId=r.productId, groupId=str(r.groupId), shopId=r.jstShopId, goal=OUTCOMES[r.saleType],
                            attemptId=str(r.attemptId), observedAt=started)
        task_id = str(UUID(request("POST", "/register", json=registration)["taskId"]))

        def read():
            item, = request("GET", "", params={"taskId": task_id})["items"]
            if any(item.get(k) != registration[k] for k in ("source","kind","groupId","objectId","shopId","attemptId")) or item["taskId"] != task_id:
                raise ClosureError(409, "上架登记身份不一致")
            return item

        item = read()
        verdict = result(r)
        if item["state"] == "pending" or (item["state"] == "review" and verdict["state"] != "review"):
            event = dict(eventId=f"{source}.{r.eventId}", taskId=task_id, attemptId=str(r.attemptId),
                         observedAt=int(r.observedAt.timestamp()), step="verify", sequence=item["sequence"]+1,
                         evidenceSha256=digest(r.model_dump(mode="json")), **verdict)
            request("POST", "/events", json=event)
            item = read()
        if any(item.get(k) != verdict.get(k) for k in ("state","outcome","reason","resultType")):
            raise ClosureError(409, "上架登记结果不一致")
        return task_id

    def once(self):
        settings = self.consumer.settings
        relay = _https_base(settings.listing_closure_relay_base_url)
        library = _https_base(settings.listing_closure_library_base_url, allow_path=True)
        base = _https_base(settings.listing_ledger_base_url, allow_path=True)
        source = settings.listing_ledger_source
        authority = hashlib.sha256((relay + "\0" + library).encode()).hexdigest()
        prefix = "ledger:" + digest([base,source,authority]) + ":"
        with self.store.transaction() as db:
            row = db.execute("""SELECT a.rowid AS pos, e.payload, (
                    SELECT f.payload FROM closure_events f WHERE f.attempt_id=a.attempt_id AND f.applied=1
                    AND f.source=e.source ORDER BY f.cursor LIMIT 1) AS first_payload
                FROM closure_attempts a CROSS JOIN closure_batches b USING(batch_id)
                CROSS JOIN closure_events e ON e.event_id=a.last_event_id AND e.attempt_id=a.attempt_id
                LEFT JOIN closure_cursors c ON c.source=?||a.attempt_id
                WHERE a.rowid>? AND e.applied=1 AND e.source=? AND b.library_base=?
                  AND a.revision>=coalesce(c.cursor,0) ORDER BY a.rowid LIMIT 1""",
                             (prefix, self.after, authority, library)).fetchone()
        self.after = row["pos"] if row else 0
        if not row:
            return False
        r = Receipt.model_validate_json(row["payload"])
        started = int(Receipt.model_validate_json(row["first_payload"]).observedAt.timestamp())
        path = Path(settings.listing_ledger_token_file)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2048:
            raise ClosureError(503, "账本授权不可用")
        credential = path.read_text(encoding="utf-8").strip()
        if not credential or not credential.isascii() or not credential.isprintable() or " " in credential:
            raise ClosureError(503, "账本授权不可用")

        def request(method, suffix, **kwargs):
            with self.consumer.client.stream(method, base+"/api/v1/task-ledger"+suffix,
                    headers={"Authorization":"Bearer "+credential}, **kwargs) as response:
                if response.status_code != 200:
                    raise ClosureError(response.status_code, "账本暂未确认")
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > 128*1024:
                        raise ClosureError(502, "账本响应异常")
                return json.loads(body)

        ledger_task_id = self._send(request, source, r, started)
        with self.store.transaction() as db:
            db.execute("""INSERT INTO closure_cursors(source,cursor) VALUES(?,?)
                ON CONFLICT(source) DO UPDATE SET cursor=max(cursor,excluded.cursor)""",
                       (prefix + str(r.attemptId), r.revision+1))
        if agent := getattr(self.consumer, "log_agent", None):
            verdict = result(r)
            agent.record("operation", "ledger.mirror", "warning" if verdict["state"] != "completed" else "info",
                         ledger_task_id=ledger_task_id, task_id=r.taskId, attempt_id=r.attemptId,
                         shop_id=r.jstShopId, group_id=r.groupId, object_id=r.productId, object_type="product",
                         reason=verdict.get("reason"))
        return True

    def run(self):
        stop = self.consumer.stop_event
        while not stop.is_set():
            try:
                active = self.once()
            except (ClosureError, OSError, ValueError, TypeError, KeyError, httpx.HTTPError):
                log.warning("上架影子登记尚未确认，保留原回执，下轮只重查账本")
                active = False
            stop.wait(0.25 if active else 10)
