"""Durable batch, attempt and relay state on the existing private mount."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from uuid import uuid4

from .schemas import Batch, Receipt, Retry, Rules


class ClosureError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ClosureStore:
    def __init__(self, path: Path | None):
        self.path = Path(path) if path else None

    def _connect(self):
        if not self.path or self.path.is_symlink():
            raise ClosureError(503, "上架闭环记录不可用")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_mode & 0o077):
                raise ClosureError(503, "上架闭环记录权限不安全")
            db = sqlite3.connect(str(self.path), timeout=15)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript("""
              CREATE TABLE IF NOT EXISTS closure_rules (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, payload TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS closure_batches (batch_id TEXT PRIMARY KEY, sale_type INTEGER NOT NULL,
                library_base TEXT NOT NULL, request_hash TEXT NOT NULL, created_at TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS closure_products (batch_id TEXT NOT NULL REFERENCES closure_batches,
                product_id TEXT NOT NULL, group_id TEXT NOT NULL, version TEXT NOT NULL, allowed_groups TEXT,
                PRIMARY KEY(batch_id,product_id));
              CREATE INDEX IF NOT EXISTS closure_products_by_product ON closure_products(product_id,batch_id);
              CREATE TABLE IF NOT EXISTS closure_attempts (attempt_id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL, product_id TEXT NOT NULL, shop_id TEXT NOT NULL, attempt_no INTEGER NOT NULL,
                retry_of TEXT, group_id TEXT NOT NULL, version TEXT NOT NULL, sale_type INTEGER NOT NULL,
                revision INTEGER NOT NULL DEFAULT -1, outcome TEXT NOT NULL DEFAULT 'waiting',
                submission TEXT, reason TEXT, evidence TEXT, task_id TEXT, last_event_id TEXT, updated_at TEXT NOT NULL,
                UNIQUE(batch_id,product_id,shop_id,attempt_no),
                FOREIGN KEY(batch_id,product_id) REFERENCES closure_products(batch_id,product_id));
              CREATE INDEX IF NOT EXISTS closure_product_shop ON closure_attempts(product_id,shop_id,batch_id,attempt_no);
              CREATE TABLE IF NOT EXISTS closure_events (source TEXT NOT NULL, event_id TEXT NOT NULL,
                event_hash TEXT NOT NULL, cursor INTEGER NOT NULL, payload TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0,
                attempt_id TEXT NOT NULL,
                PRIMARY KEY(source,event_id));
              CREATE INDEX IF NOT EXISTS closure_feed_position ON closure_events(source,cursor) WHERE applied=0;
              CREATE INDEX IF NOT EXISTS closure_unmatched ON closure_events(applied,attempt_id,cursor);
              CREATE TABLE IF NOT EXISTS closure_cursors (source TEXT PRIMARY KEY, cursor INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS closure_health (id INTEGER PRIMARY KEY CHECK(id=1), status TEXT NOT NULL, checked_at TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS closure_dirty_products (batch_id TEXT NOT NULL, product_id TEXT NOT NULL,
                PRIMARY KEY(batch_id,product_id));
              CREATE TABLE IF NOT EXISTS closure_moves (batch_id TEXT NOT NULL, product_id TEXT NOT NULL,
                source_group TEXT NOT NULL, target_group TEXT NOT NULL, version TEXT NOT NULL,
                rule_version INTEGER NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, error TEXT,
                updated_at TEXT NOT NULL, PRIMARY KEY(batch_id,product_id));
              CREATE TABLE IF NOT EXISTS closure_move_history (sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL, product_id TEXT NOT NULL, payload TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS closure_move_status ON closure_moves(status,updated_at);
            """)
            return db
        except (OSError, sqlite3.Error):
            raise ClosureError(503, "上架闭环记录不可用") from None

    @contextmanager
    def transaction(self):
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except (sqlite3.Error, OSError):
            db.rollback()
            raise ClosureError(503, "上架闭环记录不可用") from None
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def rules_locked(db):
        row = db.execute("SELECT version,payload FROM closure_rules WHERE id=1").fetchone()
        return Rules(version=row["version"], **json.loads(row["payload"])) if row else Rules()

    def rules(self):
        with self.transaction() as db:
            return self.rules_locked(db)

    def save_rules(self, rules: Rules):
        with self.transaction() as db:
            current = self.rules_locked(db)
            if rules.version != current.version:
                raise ClosureError(409, "上架分组规则已变化，请刷新后重试")
            payload = rules.model_dump(mode="json", exclude={"version"})
            db.execute("INSERT INTO closure_rules VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version,payload=excluded.payload",
                       (current.version + 1, encoded(payload)))
            return Rules(version=current.version + 1, **payload)

    @staticmethod
    def register_locked(db, batch: Batch, allowed_groups, library_base):
        payload = batch.model_dump(mode="json")
        batch_id, request_hash = str(batch.batchId), digest(payload)
        existing = db.execute("SELECT request_hash,library_base FROM closure_batches WHERE batch_id=?", (batch_id,)).fetchone()
        if existing:
            if existing["request_hash"] != request_hash or existing["library_base"] != library_base:
                raise ClosureError(409, "批次编号已用于其他商品或店铺")
            return
        for product in batch.products:
            for shop in product.shopIds:
                history = db.execute("SELECT batch_id,attempt_no,outcome,submission,reason FROM closure_attempts "
                    "WHERE product_id=? AND shop_id=? ORDER BY batch_id,attempt_no", (product.productId,shop)).fetchall()
                if history:
                    latest = {row["batch_id"]: row for row in history}
                    safe_history = all(row["outcome"] in {"not_submitted", "attribute_failed", "failed"}
                                       and row["submission"] in {"not_submitted", "submitted"} for row in history)
                    cancelled = all(row["outcome"] == "not_submitted" and row["submission"] == "not_submitted" and
                                    row["reason"] in {"cancelled_before_claim", "stopped_before_submit"} for row in latest.values())
                    if not safe_history or not cancelled:
                        raise ClosureError(409, "该商品与店铺已有未结或其他上架记录，请检查原批次")
        db.execute("INSERT INTO closure_batches VALUES(?,?,?,?,?)", (batch_id, batch.saleType, library_base, request_hash, timestamp()))
        for product in batch.products:
            db.execute("INSERT INTO closure_products VALUES(?,?,?,?,?)", (batch_id, product.productId,
                str(product.groupId), product.productVersion, encoded(sorted(allowed_groups)) if allowed_groups is not None else None))
            for shop in product.shopIds:
                db.execute("INSERT INTO closure_attempts(attempt_id,batch_id,product_id,shop_id,attempt_no,group_id,version,sale_type,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (str(uuid4()), batch_id, product.productId, shop, 1, str(product.groupId), product.productVersion, batch.saleType, timestamp()))

    @staticmethod
    def retry_locked(db, request: Retry):
        batch_id, product_id, shop_id = str(request.batchId), request.productId, request.shopId
        already = db.execute("SELECT * FROM closure_attempts WHERE attempt_id=?", (str(request.attemptId),)).fetchone()
        if already:
            if (already["batch_id"], already["product_id"], already["shop_id"], already["retry_of"], already["group_id"], already["version"]) != (
                batch_id, product_id, shop_id, str(request.previousAttemptId), str(request.groupId), request.productVersion):
                raise ClosureError(409, "重试编号已被使用")
            return
        prior = db.execute("SELECT * FROM closure_attempts WHERE batch_id=? AND product_id=? AND shop_id=? ORDER BY attempt_no DESC LIMIT 1",
                           (batch_id, product_id, shop_id)).fetchone()
        retryable = prior and (prior["outcome"] in {"attribute_failed", "failed"} and prior["submission"] != "unknown" or
            prior["outcome"] == "not_submitted" and prior["submission"] == "not_submitted" and prior["reason"] == "preparation_not_started")
        if not prior or prior["attempt_id"] != str(request.previousAttemptId) or not retryable:
            raise ClosureError(409, "该店铺商品未明确失败、已取消、待确认或已成功，不能重试")
        move = db.execute("SELECT * FROM closure_moves WHERE batch_id=? AND product_id=?", (batch_id,product_id)).fetchone()
        if move and (move["status"] == "pending" or move["status"] == "completed" and move["kind"] == "published"):
            raise ClosureError(409, "商品正在转组或已上架，请先检查")
        if move and move["status"] != "superseded":
            db.execute("INSERT INTO closure_move_history(batch_id,product_id,payload) VALUES(?,?,?)",
                       (batch_id,product_id,encoded(dict(move))))
            db.execute("UPDATE closure_moves SET status='superseded',updated_at=? WHERE batch_id=? AND product_id=?",
                       (timestamp(),batch_id,product_id))
        db.execute("UPDATE closure_products SET group_id=?,version=? WHERE batch_id=? AND product_id=?",
                   (str(request.groupId), request.productVersion, batch_id, product_id))
        db.execute("INSERT INTO closure_attempts(attempt_id,batch_id,product_id,shop_id,attempt_no,retry_of,group_id,version,sale_type,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (str(request.attemptId), batch_id, product_id, shop_id, prior["attempt_no"]+1, prior["attempt_id"],
                    str(request.groupId), request.productVersion, prior["sale_type"], timestamp()))
        db.execute("INSERT OR IGNORE INTO closure_dirty_products VALUES(?,?)", (batch_id,product_id))

    @staticmethod
    def _apply_locked(db, receipt: Receipt):
        row = db.execute("SELECT a.*,b.library_base FROM closure_attempts a JOIN closure_batches b USING(batch_id) "
                         "WHERE a.attempt_id=?", (str(receipt.attemptId),)).fetchone()
        if not row:
            return 0  # Out-of-order registration: retain for later reconciliation.
        expected = (row["library_base"],row["batch_id"],row["product_id"],row["shop_id"],row["group_id"],row["version"],row["sale_type"],row["attempt_no"])
        actual = (receipt.libraryBase,str(receipt.batchId),receipt.productId,receipt.jstShopId,str(receipt.groupId),
                  receipt.expectedProductVersion,receipt.saleType,receipt.attempt)
        if actual != expected:
            return -1  # Never apply a receipt to a different target or version.
        if row["task_id"] and row["task_id"] != receipt.taskId:
            return -1
        if receipt.revision == row["revision"]:
            return 1 if row["last_event_id"] == receipt.eventId else -1
        if receipt.revision < row["revision"]:
            return 1
        if row["outcome"] == "published":
            return -1
        db.execute("UPDATE closure_attempts SET revision=?,outcome=?,submission=?,reason=?,evidence=?,task_id=?,last_event_id=?,updated_at=? WHERE attempt_id=?",
                   (receipt.revision,receipt.outcome,receipt.submissionState,receipt.reasonCode,
                    encoded(receipt.platform.model_dump(mode="json")) if receipt.platform else None,
                    receipt.taskId,receipt.eventId,timestamp(),str(receipt.attemptId)))
        if not db.execute("SELECT 1 FROM closure_attempts WHERE batch_id=? AND product_id=? AND shop_id=? AND attempt_no>? LIMIT 1",
                          (row["batch_id"],row["product_id"],row["shop_id"],row["attempt_no"])).fetchone():
            db.execute("INSERT OR IGNORE INTO closure_dirty_products VALUES(?,?)", (row["batch_id"],row["product_id"]))
        return 1

    def accept_page(self, source: str, base: str, after: str, page: dict, *, event_source: str | None = None):
        event_source = event_source or source
        if not isinstance(page, dict) or set(page) != {"items", "nextCursor", "hasMore"} or not isinstance(page["items"], list) or len(page["items"]) > 200 or type(page["hasMore"]) is not bool:
            raise ClosureError(502, "上架回执分页格式无效")
        try:
            next_cursor = int(page["nextCursor"])
            if not isinstance(page["nextCursor"], str) or not page["nextCursor"].isascii() or not page["nextCursor"].isdigit():
                raise ValueError()
            records = [Receipt.model_validate(item) for item in page["items"]]
            positions = [int(item.cursor) for item in records]
            if (page["hasMore"] and not records or any(item.libraryBase != base for item in records) or
                positions != sorted(set(positions)) or any(x <= int(after) for x in positions) or
                next_cursor != (positions[-1] if positions else int(after))):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise ClosureError(502, "上架回执内容或游标无效") from None
        with self.transaction() as db:
            row = db.execute("SELECT cursor FROM closure_cursors WHERE source=?", (source,)).fetchone()
            if (row["cursor"] if row else 0) != int(after):
                raise ClosureError(409, "回执游标已变化，请重试")
            for record in records:
                payload = record.model_dump(mode="json")
                event_hash = digest(payload)
                previous = db.execute("SELECT event_hash FROM closure_events WHERE source=? AND event_id=?", (event_source,record.eventId)).fetchone()
                if previous:
                    if previous["event_hash"] != event_hash:
                        raise ClosureError(409, "回执编号内容冲突，已暂停读取")
                    continue
                applied = self._apply_locked(db, record)
                db.execute("INSERT INTO closure_events VALUES(?,?,?,?,?,?,?)", (event_source,record.eventId,event_hash,int(record.cursor),encoded(payload),applied,str(record.attemptId)))
            db.execute("INSERT INTO closure_cursors VALUES(?,?) ON CONFLICT(source) DO UPDATE SET cursor=excluded.cursor", (source,next_cursor))
        return len(records)

    def replay_unmatched(self):
        with self.transaction() as db:
            rows = db.execute("SELECT e.source,e.event_id,e.payload FROM closure_events e "
                              "JOIN closure_attempts a ON a.attempt_id=e.attempt_id "
                              "WHERE e.applied=0 ORDER BY e.cursor LIMIT 200").fetchall()
            for row in rows:
                applied = self._apply_locked(db, Receipt.model_validate_json(row["payload"]))
                if applied:
                    db.execute("UPDATE closure_events SET applied=? WHERE source=? AND event_id=?", (applied,row["source"],row["event_id"]))

    def cursor(self, source):
        with self.transaction() as db:
            row = db.execute("SELECT cursor FROM closure_cursors WHERE source=?", (source,)).fetchone()
            return str(row["cursor"] if row else 0)

    def set_health(self, status):
        with self.transaction() as db:
            db.execute("INSERT INTO closure_health VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,checked_at=excluded.checked_at",
                       (status,timestamp()))

    def health(self):
        with self.transaction() as db:
            row = db.execute("SELECT status,checked_at FROM closure_health WHERE id=1").fetchone()
            counts = dict(db.execute("SELECT applied,COUNT(*) FROM closure_events WHERE applied IN (0,-1) GROUP BY applied").fetchall())
            pending = db.execute("SELECT COUNT(*) FROM closure_moves WHERE status='pending'").fetchone()[0]
            conflicts = db.execute("SELECT COUNT(*) FROM closure_moves WHERE status='conflict'").fetchone()[0]
            return {"status": row["status"] if row else "not_started", "checkedAt": row["checked_at"] if row else None,
                    "unmatchedReceipts": counts.get(0,0), "invalidReceipts": counts.get(-1,0),
                    "pendingMoves": pending, "moveConflicts": conflicts}

    def batch(self, batch_id):
        with self.transaction() as db:
            batch = db.execute("SELECT * FROM closure_batches WHERE batch_id=?", (batch_id,)).fetchone()
            if not batch:
                raise ClosureError(404, "上架批次不存在")
            products = [dict(row) for row in db.execute("SELECT * FROM closure_products WHERE batch_id=? ORDER BY product_id", (batch_id,))]
            attempts = [dict(row) for row in db.execute("SELECT * FROM closure_attempts WHERE batch_id=? ORDER BY product_id,shop_id,attempt_no", (batch_id,))]
            moves = [dict(row) for row in db.execute("SELECT * FROM closure_moves WHERE batch_id=?", (batch_id,))]
            return {"batch": dict(batch), "products": products, "attempts": attempts, "moves": moves}

    def latest_products(self, product_ids, shop_id=None, library_base=None):
        if not product_ids:
            return []
        marks = ",".join("?" for _ in product_ids)
        # Filter before ranking. A later batch at shop B must not hide shop A.
        target = ""
        values = list(product_ids)
        if shop_id:
            target = """ AND EXISTS (SELECT 1 FROM closure_attempts t
                WHERE t.product_id=p.product_id AND t.shop_id=? AND t.batch_id=p.batch_id)"""
            values.append(shop_id)
        if library_base:
            target += " AND b.library_base=?"
            values.append(library_base.rstrip("/"))
        with self.transaction() as db:
            products = db.execute(f"""
              SELECT * FROM (
                SELECT p.product_id,p.batch_id,b.sale_type,b.library_base,
                  ROW_NUMBER() OVER(PARTITION BY p.product_id ORDER BY b.rowid DESC) AS position
                FROM closure_products p JOIN closure_batches b USING(batch_id)
                WHERE p.product_id IN ({marks}){target}
              ) WHERE position=1
            """, values).fetchall()
            if not products:
                return []
            clauses = " OR ".join("(a.batch_id=? AND a.product_id=?)" for _ in products)
            params = [value for row in products for value in (row["batch_id"],row["product_id"])]
            shop_filter = " AND a.shop_id=?" if shop_id else ""
            attempts = db.execute(f"SELECT a.* FROM closure_attempts a WHERE ({clauses}){shop_filter} AND a.attempt_no=("
                "SELECT MAX(x.attempt_no) FROM closure_attempts x WHERE x.batch_id=a.batch_id AND x.product_id=a.product_id AND x.shop_id=a.shop_id) "
                "ORDER BY a.product_id,a.shop_id", [*params, shop_id] if shop_id else params).fetchall()
            moves = db.execute("SELECT * FROM closure_moves WHERE " + " OR ".join("(batch_id=? AND product_id=?)" for _ in products), params).fetchall()
            by_product, by_move = {}, {(row["batch_id"],row["product_id"]): row for row in moves}
            for row in attempts:
                by_product.setdefault((row["batch_id"],row["product_id"]), []).append(row)
            result = []
            for product in products:
                key = (product["batch_id"],product["product_id"])
                move = by_move.get(key)
                result.append({"productId": product["product_id"], "batchId": product["batch_id"],
                    "saleType": product["sale_type"], "libraryBase": product["library_base"],
                    "shops": [{"shopId": row["shop_id"], "attemptId": row["attempt_id"], "attempt": row["attempt_no"],
                               "taskId": row["task_id"], "outcome": row["outcome"], "submissionState": row["submission"],
                               "reasonCode": row["reason"]} for row in by_product.get(key, [])],
                    "move": {"status": move["status"], "kind": move["kind"], "targetGroupId": move["target_group"],
                             "error": move["error"]} if move and move["status"] != "superseded" else None})
            return result
