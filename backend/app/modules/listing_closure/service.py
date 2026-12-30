"""Registration and guarded, crash-recoverable group transitions."""
import hashlib
import json

from sqlalchemy import text

from app.modules.ai_workflow.service import WorkflowError, WorkflowService, _group_allowed
from app.modules.products.queries import group_scope_sql
from .schemas import Batch, MoveRetry, Retry, Rules
from .store import ClosureError, ClosureStore, timestamp


def _version(product):
    package = product.get("package")
    if package is None:
        raise ClosureError(409, "商品缺少数据包")
    return hashlib.sha256(package.encode("utf-8")).hexdigest()


def _check_product(conn, product_id, group, version, principal):
    product = WorkflowService._product(conn, product_id, principal)
    if not product:
        raise ClosureError(404, "商品不存在或无权访问")
    if product["group_id"] != group or _version(product) != version:
        raise ClosureError(409, "商品内容或分组已变化，请重新读取")
    return product


class ClosureService:
    def __init__(self, engine, store: ClosureStore, library_base=None, *, categories_only=False):
        self.categories_only = categories_only
        self.engine, self.store, self.library_base = engine, store, library_base

    def register(self, batch: Batch, principal):
        from .consumer import _https_base
        base = _https_base(self.library_base, allow_path=True)
        # All closure operations acquire SQLite before PostgreSQL.  Keeping the
        # SQLite lock through the PG commit serializes rule changes and moves.
        with self.store.transaction() as db:
            existing = db.execute("SELECT request_hash,library_base FROM closure_batches WHERE batch_id=?", (str(batch.batchId),)).fetchone()
            if existing:
                from .store import digest
                if existing["request_hash"] != digest(batch.model_dump(mode="json")) or existing["library_base"] != base:
                    raise ClosureError(409, "批次编号已用于其他商品或店铺")
            if not existing:
                with self.engine.begin() as conn:
                    for item in sorted(batch.products, key=lambda value: value.productId):
                        _check_product(conn, item.productId, str(item.groupId), item.productVersion, principal)
                    rules = self.store.rules_locked(db)
                    if rules.enabled and not self.categories_only:
                        for group_id in (rules.publishedGroupId, rules.attributeFailedGroupId):
                            try:
                                _group_allowed(principal, str(group_id))
                                WorkflowService._destination(conn, str(group_id))
                            except WorkflowError as error:
                                raise ClosureError(error.status, str(error)) from None
                    self.store.register_locked(db, batch, principal.groups, base)
        self.store.replay_unmatched()
        return self.read(str(batch.batchId), principal)

    def retry(self, request: Retry, principal):
        with self.store.transaction() as db:
            with self.engine.begin() as conn:
                _check_product(conn, request.productId, str(request.groupId), request.productVersion, principal)
                product = db.execute("SELECT allowed_groups FROM closure_products WHERE batch_id=? AND product_id=?",
                                     (str(request.batchId),request.productId)).fetchone()
                if not product:
                    raise ClosureError(404, "商品不在该上架批次")
                allowed = json.loads(product["allowed_groups"]) if product["allowed_groups"] is not None else None
                if allowed is not None and str(request.groupId) not in allowed:
                    raise ClosureError(403, "原任务不允许访问该分组")
                self.store.retry_locked(db, request)
        self.store.replay_unmatched()
        return self.read(str(request.batchId), principal)

    def read(self, batch_id, principal):
        data = self.store.batch(batch_id)
        product_ids = [row["product_id"] for row in data["products"]]
        scope, params = group_scope_sql(principal.groups, "p")
        with self.engine.connect() as conn:
            visible = {row[0] for row in conn.execute(text("SELECT p.product_id FROM products p "
                "WHERE p.product_id=ANY(CAST(:ids AS text[]))" + scope), {"ids": product_ids, **params})}
            if visible != set(product_ids):
                raise ClosureError(404, "批次不存在或包含无权访问的商品")
        moves = {row["product_id"]: row for row in data["moves"]}
        by_product = {}
        for row in data["attempts"]:
            by_product.setdefault(row["product_id"], []).append(row)
        result = []
        for product in data["products"]:
            attempts = by_product.get(product["product_id"], [])
            shops = {}
            for row in attempts:
                entry = {"attemptId": row["attempt_id"], "attempt": row["attempt_no"], "retryOfAttemptId": row["retry_of"],
                         "groupId": row["group_id"], "productVersion": row["version"], "revision": row["revision"],
                         "taskId": row["task_id"],
                         "outcome": row["outcome"], "submissionState": row["submission"], "reasonCode": row["reason"],
                         "platform": {k: v for k, v in json.loads(row["evidence"]).items() if k != "skuLinks"} if row["evidence"] else None}
                shops.setdefault(row["shop_id"], []).append(entry)
            move = moves.get(product["product_id"])
            result.append({"productId": product["product_id"], "groupId": product["group_id"], "productVersion": product["version"],
                           "shops": [{"shopId": shop, "current": history[-1], "history": history} for shop, history in shops.items()],
                           "move": {"status": move["status"], "kind": move["kind"], "targetGroupId": move["target_group"],
                                    "error": move["error"]} if move else None})
        return {"batchId": batch_id, "libraryBase": data["batch"]["library_base"], "saleType": data["batch"]["sale_type"], "products": result}

    def _visible(self, product_ids, principal):
        if not product_ids:
            return []
        scope, params = group_scope_sql(principal.groups, "p")
        with self.engine.connect() as conn:
            visible = [row[0] for row in conn.execute(text("SELECT p.product_id FROM products p "
                "WHERE p.product_id=ANY(CAST(:ids AS text[]))" + scope), {"ids": product_ids, **params})]
        return visible

    def query(self, product_ids, principal, shop_id=None):
        return self.store.latest_products(self._visible(product_ids, principal), shop_id, self.library_base)

    def shop_history(self, consumer, product_ids, principal, window, shop):
        visible = set(self._visible(product_ids, principal))
        ids = [pid for pid in product_ids if pid in visible]
        if not ids:
            return []
        states = consumer.shop_history(window, shop, ids)
        if principal.groups is not None:
            visible = set(self._visible(ids, principal))
            ids = [pid for pid in ids if pid in visible]
        previous = {row["productId"]: row for row in self.store.latest_products(ids, shop, self.library_base)}
        result = []
        for pid in ids:
            state = states[pid]
            entry = {"productId": pid}
            if batch := previous.get(pid):
                attempt, = batch["shops"]
                entry.update(batchId=batch["batchId"], attemptId=attempt["attemptId"])
                outcome = attempt["outcome"]
                if outcome in ("pending", "waiting") or attempt["submissionState"] == "unknown":
                    if state in ("no_record", "failed"):
                        state = "uncertain"
                elif state in ("no_record", "failed", "success") and outcome in (
                        "published", "warehouse_saved", "draft_saved"):
                    state = outcome
                elif state == "no_record" and outcome in ("failed", "attribute_failed"):
                    state = "failed"
            result.append(dict(entry, state=state))
        return result

    def identities(self, product_ids, principal):
        from .identities import lookup
        return lookup(self.store, self.library_base, self._visible(product_ids, principal))

    def save_rules(self, rules: Rules, principal):
        if principal.groups is not None:
            raise ClosureError(403, "受分组限制的 Token 无权修改上架规则")
        with self.store.transaction() as db:
            old = self.store.rules_locked(db)
            if old.version != rules.version:
                raise ClosureError(409, "上架分组规则已变化，请刷新后重试")
            with self.engine.begin() as conn:
                for group in (rules.publishedGroupId, rules.attributeFailedGroupId):
                    if group:
                        try:
                            WorkflowService._destination(conn, str(group))
                        except WorkflowError as error:
                            raise ClosureError(error.status, str(error)) from None
            from .store import encoded
            payload = rules.model_dump(mode="json", exclude={"version"})
            db.execute("INSERT INTO closure_rules VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version,payload=excluded.payload",
                       (old.version + 1, encoded(payload)))
        return Rules(version=old.version + 1, **payload)

    @staticmethod
    def _decision(db, batch_id, product_id, sale_type):
        attempts = db.execute("SELECT a.* FROM closure_attempts a WHERE a.batch_id=? AND a.product_id=? AND a.attempt_no=("
            "SELECT MAX(x.attempt_no) FROM closure_attempts x WHERE x.batch_id=a.batch_id AND x.product_id=a.product_id AND x.shop_id=a.shop_id)",
            (batch_id,product_id)).fetchall()
        if not attempts:
            return None
        if sale_type == 0 and all(row["outcome"] == "published" for row in attempts):
            return "published"
        if (any(row["outcome"] == "attribute_failed" for row in attempts) and
                all(row["outcome"] in {"published", "attribute_failed", "failed"} and row["submission"] != "unknown" for row in attempts)):
            return "attribute_failed"
        return None

    def schedule_moves(self, limit=25):
        if self.categories_only:
            return 0
        with self.store.transaction() as db:
            rules = self.store.rules_locked(db)
            if not rules.enabled:
                return
            candidates = db.execute("SELECT p.*,b.sale_type,m.status AS move_status FROM closure_dirty_products d "
                "JOIN closure_products p USING(batch_id,product_id) JOIN closure_batches b USING(batch_id) "
                "LEFT JOIN closure_moves m ON m.batch_id=p.batch_id AND m.product_id=p.product_id "
                "ORDER BY d.batch_id,d.product_id LIMIT ?", (limit,)).fetchall()
            for product in candidates:
                db.execute("DELETE FROM closure_dirty_products WHERE batch_id=? AND product_id=?", (product["batch_id"],product["product_id"]))
                if product["move_status"] not in (None,"superseded"):
                    continue
                kind = self._decision(db, product["batch_id"], product["product_id"], product["sale_type"])
                if not kind:
                    continue
                target = str(rules.publishedGroupId if kind == "published" else rules.attributeFailedGroupId)
                allowed = json.loads(product["allowed_groups"]) if product["allowed_groups"] else None
                status, error = ("conflict", "原任务没有目标分组权限") if allowed is not None and target not in allowed else ("pending", None)
                db.execute("INSERT INTO closure_moves VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(batch_id,product_id) DO UPDATE SET "
                    "source_group=excluded.source_group,target_group=excluded.target_group,version=excluded.version,"
                    "rule_version=excluded.rule_version,kind=excluded.kind,status=excluded.status,error=excluded.error,updated_at=excluded.updated_at",
                    (product["batch_id"],product["product_id"],product["group_id"],target,product["version"],rules.version,kind,status,error,timestamp()))

    def retry_move(self, request: MoveRetry, principal):
        batch_id, product_id = str(request.batchId), request.productId
        with self.store.transaction() as db:
            move = db.execute("SELECT * FROM closure_moves WHERE batch_id=? AND product_id=?", (batch_id,product_id)).fetchone()
            product = db.execute("SELECT p.*,b.sale_type FROM closure_products p JOIN closure_batches b USING(batch_id) "
                                 "WHERE p.batch_id=? AND p.product_id=?", (batch_id,product_id)).fetchone()
            rules = self.store.rules_locked(db)
            if not move or move["status"] != "conflict" or not product or not rules.enabled:
                raise ClosureError(409, "当前没有可重试的转组冲突或规则未启用")
            if product["version"] != request.productVersion:
                raise ClosureError(409, "商品版本不再是上架确认版本，请重新上架核对")
            kind = self._decision(db, batch_id, product_id, product["sale_type"])
            if not kind or kind != move["kind"]:
                raise ClosureError(409, "逐店结果已变化，请重新核对")
            target = str(rules.publishedGroupId if kind == "published" else rules.attributeFailedGroupId)
            allowed = json.loads(product["allowed_groups"]) if product["allowed_groups"] else None
            if allowed is not None and target not in allowed:
                raise ClosureError(403, "原上架任务不允许目标分组")
            with self.engine.begin() as conn:
                _check_product(conn, product_id, str(request.groupId), request.productVersion, principal)
                try:
                    _group_allowed(principal, target)
                    WorkflowService._destination(conn, target)
                except WorkflowError as error:
                    raise ClosureError(error.status, str(error)) from None
            from .store import encoded
            db.execute("INSERT INTO closure_move_history(batch_id,product_id,payload) VALUES(?,?,?)", (batch_id,product_id,encoded(dict(move))))
            db.execute("UPDATE closure_moves SET source_group=?,target_group=?,version=?,rule_version=?,status='pending',error=NULL,updated_at=? "
                       "WHERE batch_id=? AND product_id=?", (str(request.groupId),target,request.productVersion,rules.version,timestamp(),batch_id,product_id))
        self.reconcile(batch_id, product_id)
        move = next(row for row in self.store.batch(batch_id)["moves"] if row["product_id"] == product_id)
        return {"batchId": batch_id, "productId": product_id, "status": move["status"], "kind": move["kind"],
                "targetGroupId": move["target_group"], "error": move["error"]}

    def reconcile(self, batch_id, product_id):
        # The prior committed intent survives a crash after PostgreSQL commits.
        with self.store.transaction() as db:
            move = db.execute("SELECT * FROM closure_moves WHERE batch_id=? AND product_id=?", (batch_id,product_id)).fetchone()
            if not move or move["status"] != "pending":
                return False
            rules = self.store.rules_locked(db)
            error = None
            with self.engine.begin() as conn:
                product = WorkflowService._product(conn, product_id)
                if not product:
                    error = "商品已不存在"
                elif not rules.enabled or rules.version != move["rule_version"]:
                    error = "上架分组规则已变化"
                elif product.get("package") is None or _version(product) != move["version"]:
                    error = "商品内容已变化"
                elif product["group_id"] not in {move["source_group"],move["target_group"]}:
                    error = "商品分组已变化，未覆盖人工操作"
                else:
                    try:
                        WorkflowService._destination(conn, move["target_group"])
                    except WorkflowError:
                        error = "目标分组不存在"
                    else:
                        if product["group_id"] == move["source_group"]:
                            conn.execute(text("UPDATE products SET group_id=CAST(:target AS uuid) WHERE product_id=:id"),
                                         {"target": move["target_group"], "id": product_id})
            # PG committed while the configuration lock was still held.
            db.execute("UPDATE closure_moves SET status=?,error=?,updated_at=? WHERE batch_id=? AND product_id=?",
                       ("conflict" if error else "completed", error, timestamp(), batch_id,product_id))
            return not error

    def reconcile_pending(self, limit=100):
        with self.store.transaction() as db:
            rows = db.execute("SELECT batch_id,product_id FROM closure_moves WHERE status='pending' ORDER BY updated_at LIMIT ?", (limit,)).fetchall()
        for row in rows:
            self.reconcile(row["batch_id"], row["product_id"])
