"""Shop-scoped listing registration and receipt lookup."""
import hashlib
import json

from sqlalchemy import text

from app.modules.ai_workflow.service import WorkflowService
from app.modules.products.queries import group_scope_sql
from .schemas import Batch, Retry
from .store import ClosureError, ClosureStore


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
    def __init__(self, engine, store: ClosureStore, library_base=None):
        self.engine, self.store, self.library_base = engine, store, library_base

    def register(self, batch: Batch, principal):
        from .consumer import _https_base
        base = _https_base(self.library_base, allow_path=True)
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
