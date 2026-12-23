"""Observe approved plans and matched shop receipts. Never dispatch, move, retry or edit a product."""
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
from threading import Thread
from time import monotonic
from uuid import UUID

import httpx

from .consumer import _https_base
from .identities import OUTCOMES, confirmed
from .relay_ledger import next_direct, read_direct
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
        self.receipt_mode = getattr(getattr(consumer, "settings", None), "listing_receipts_after", None) is not None
        self.after = self.relay_after = 0
        self.direct_turn = False
        self.thread = Thread(target=self.run, name="listing-shadow", daemon=True)

    def _send(self, request, source, plan, r, started):
        registration = dict(eventId=f"{source}.listing.{plan['attempt_id']}", kind="listing", source=source,
                            objectId=plan["product_id"], groupId=plan["group_id"], shopId=plan["shop_id"],
                            goal=OUTCOMES[plan["sale_type"]], attemptId=plan["attempt_id"], observedAt=started)
        task_id = str(UUID(request("POST", "/register", json=registration)["taskId"]))

        def read():
            item, = request("GET", "", params={"taskId": task_id})["items"]
            if any(item.get(k) != registration[k] for k in ("source","kind","groupId","objectId","shopId","attemptId")) or item["taskId"] != task_id:
                raise ClosureError(409, "上架登记身份不一致")
            return item

        item = read()
        if r is None:
            if item["state"] != "pending" or item["sequence"] != 1:
                raise ClosureError(409, "上架待执行登记与原计划不一致")
            return task_id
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
        if self.receipt_mode:
            from .receipt_ledger import mirror
            return mirror(self, self._request())
        relay = _https_base(settings.listing_closure_relay_base_url)
        library = _https_base(settings.listing_closure_library_base_url, allow_path=True)
        base = _https_base(settings.listing_ledger_base_url, allow_path=True)
        source = settings.listing_ledger_source
        authority = hashlib.sha256((relay + "\0" + library).encode()).hexdigest()
        prefix = "ledger:" + digest([base,source,authority]) + ":"
        self.direct_turn = not self.direct_turn
        for direct in (self.direct_turn, not self.direct_turn):
            if direct:
                data, self.relay_after = next_direct(self.consumer, prefix, authority, library, self.relay_after)
                if not data:
                    continue
                r, started = data
                row = read_direct(self.consumer, r)
            else:
                plan, more = self._planned(prefix, authority, library)
                if not plan:
                    continue
                row, r, started = plan
            break
        else:
            return more or bool(self.relay_after)
        request = self._request()
        ledger_task_id = self._send(request, source, row, r, started)
        if r and (agent := getattr(self.consumer, "log_agent", None)):
            verdict = result(r)
            recorded = agent.record("operation", "ledger.mirror", "warning" if verdict["state"] != "completed" else "info",
                                    ledger_task_id=ledger_task_id, task_id=r.taskId, attempt_id=r.attemptId,
                                    shop_id=r.jstShopId, group_id=r.groupId, object_id=r.productId,
                                    object_type="product", reason=verdict.get("reason"))
            if recorded is False:
                raise ClosureError(503, "上架日志尚未入队")
        with self.store.transaction() as db:
            db.execute("""INSERT INTO closure_cursors(source,cursor) VALUES(?,?)
                ON CONFLICT(source) DO UPDATE SET cursor=max(cursor,excluded.cursor)""",
                       (prefix + row["attempt_id"], row["revision"]+1))
        return True

    def _request(self):
        settings = self.consumer.settings
        base = _https_base(settings.listing_ledger_base_url, allow_path=True)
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
                    if len(body) > (2*1024*1024 if self.receipt_mode else 128*1024):
                        raise ClosureError(502, "账本响应异常")
                return json.loads(body)

        return request

    def _planned(self, prefix, authority, library):
        settings = self.consumer.settings
        cutoff = settings.listing_ledger_start_at
        earliest = (datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec="seconds")
                    if cutoff else None)
        # Each pass touches at most 512 consecutive attempt keys, even when the whole
        # history is already acknowledged. Only match explicitly registered plans here.
        with self.store.transaction() as db:
            end = self.after + 512
            row = db.execute("""SELECT a.rowid AS pos, a.*, e.payload, (
                    SELECT f.payload FROM closure_events f WHERE f.attempt_id=a.attempt_id AND f.applied=1
                    AND f.source=e.source ORDER BY f.cursor LIMIT 1) AS first_payload
                FROM closure_attempts a CROSS JOIN closure_batches b USING(batch_id)
                LEFT JOIN closure_cursors c ON c.source=?||a.attempt_id
                LEFT JOIN closure_events e ON e.source=? AND e.event_id=a.last_event_id
                    AND e.attempt_id=a.attempt_id AND e.applied=1
                WHERE a.rowid>? AND a.rowid<=? AND b.library_base=?
                  AND (a.revision>=coalesce(c.cursor,0) AND e.payload IS NOT NULL
                        AND (? IS NULL OR b.created_at>=? OR c.cursor IS NOT NULL) OR
                       (a.revision=-1 AND a.outcome='waiting' AND a.last_event_id IS NULL
                        AND a.task_id IS NULL AND c.cursor IS NULL AND b.created_at>=?))
                ORDER BY a.rowid LIMIT 1""", (prefix, authority, self.after, end, library, earliest, earliest, earliest)).fetchone()
            if not row:
                more = db.execute("SELECT 1 FROM closure_attempts WHERE rowid>? LIMIT 1", (end,)).fetchone()
                self.after = end if more else 0
                return None, bool(more)
            self.after = row["pos"]
            r = Receipt.model_validate_json(row["payload"]) if row["payload"] else None
            if r and (str(r.batchId), str(r.attemptId), r.attempt, r.taskId, r.productId, r.jstShopId,
                      str(r.groupId), r.expectedProductVersion, r.saleType, r.revision, r.libraryBase) != (
                    row["batch_id"], row["attempt_id"], row["attempt_no"], row["task_id"], row["product_id"],
                    row["shop_id"], row["group_id"], row["version"], row["sale_type"], row["revision"], library):
                raise ClosureError(409, "原始上架计划与回执不一致")
            start_key = prefix+"start:"+row["attempt_id"]
            if not r:
                # Freeze before POST. A receipt can arrive between a lost ACK and a restart.
                start = int(datetime.fromisoformat(row["updated_at"]).timestamp())
                db.execute("INSERT OR IGNORE INTO closure_cursors VALUES(?,?)", (start_key, start))
            saved = db.execute("SELECT cursor FROM closure_cursors WHERE source=?", (start_key,)).fetchone()
            started = saved[0] if saved else int(Receipt.model_validate_json(row["first_payload"]).observedAt.timestamp())
        return (row, r, started), False

    def _generation(self):
        # Both tables are append-only. Two indexed end lookups avoid rescanning
        # a large acknowledged history at every idle poll.
        with self.store.transaction() as db:
            return tuple(db.execute("""SELECT (SELECT max(rowid) FROM closure_attempts),
                     (SELECT max(rowid) FROM closure_events)""").fetchone())

    def run(self):
        stop = self.consumer.stop_event
        idle = sweep = None
        retry = False
        recheck_at = 0
        while not stop.is_set():
            try:
                if sweep is None and not self.receipt_mode:
                    sweep = self._generation()
                    if idle == sweep and monotonic() < recheck_at:
                        sweep = None
                        stop.wait(10)
                        continue
                active = self.once()
                if not active:
                    idle = None if retry else sweep
                    retry, sweep = False, None
                    recheck_at = monotonic() + 300
            except Exception:
                log.warning("上架影子登记尚未确认，保留原回执，下轮只重查账本")
                idle = sweep = None
                retry = True
                active = False
            stop.wait(0.25 if active else 10)
