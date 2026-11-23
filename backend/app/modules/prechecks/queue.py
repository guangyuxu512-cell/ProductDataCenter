"""Claim and finish automatic checks without modifying product packages."""
from copy import deepcopy
import json
import logging
from sqlalchemy import Engine, text
from app.modules.products.queries import group_scope_sql
from app.modules.products.title import title_units
from .group_rules import GroupRuleStore, GroupRules, RulesUnavailable, destination


_WAITING_WORKER_RESULT = "worker_result_pending"
_WAITING_WORKER_DEVICE = "worker_dispatch_unavailable"
SESSION_READ_INCOMPLETE_MESSAGE = "读取本机店铺会话未完成"
log = logging.getLogger(__name__)


def present_result(result):
    """Hide obsolete app-generated rule hints without claiming validation passed."""
    if not isinstance(result, dict):
        return result
    value = deepcopy(result)
    value.pop("_worker_receipt", None)
    issues = value.get("issues")
    details = value.get("issueDetails")
    def obsolete(message):
        return isinstance(message, str) and message.endswith("规则待核对")
    filtered_issues = [message for message in issues if not obsolete(message)] if isinstance(issues, list) else issues
    filtered_details = [item for item in details if not (isinstance(item, dict) and obsolete(item.get("message")))] \
        if isinstance(details, list) else details
    if filtered_issues != issues or filtered_details != details:
        value["issues"] = filtered_issues if isinstance(filtered_issues, list) else []
        if isinstance(filtered_details, list):
            value["issueDetails"] = filtered_details
        value["status"] = "failed"
    # Older completed checks predate the title-length rule. Show the local
    # issue without rerunning a platform check or rewriting the product.
    title = value.get("title")
    if isinstance(title, str) and title_units(title.strip()) > 60:
        details = value.get("issueDetails") if isinstance(value.get("issueDetails"), list) else []
        if not any(isinstance(item, dict) and item.get("code") == "title_too_long" for item in details):
            value["issueDetails"] = [*details, {"code": "title_too_long", "message": "商品标题长度超过 60",
                                                 "tab": "base", "fieldId": "title"}]
            current = value.get("issues") if isinstance(value.get("issues"), list) else []
            value["issues"] = [*current, "商品标题长度超过 60"]
        if value.get("status") == "ready":
            value["status"] = "needs_completion"
    if value.get("status") == "failed" and isinstance(value.get("issues"), list):
        value["issues"] = [SESSION_READ_INCOMPLETE_MESSAGE if issue == "本机店铺登录状态不可用" else issue
                           for issue in value["issues"]]
        if not value["issues"]:
            # Older failed results did not record why validation was incomplete.
            value["issues"] = ["预检未完成，请重试"]
    return value


class PrecheckQueue:
    def __init__(self, engine: Engine, group_rules: GroupRuleStore | None = None, workflow_store=None):
        self.engine = engine
        self.group_rules = group_rules
        self.workflow_store = workflow_store

    def claim(self, limit: int) -> list[dict]:
        with self.engine.begin() as conn:
            rows = conn.execute(text("""WITH next AS (
                SELECT product_id FROM product_prechecks
                WHERE (state='pending' AND available_at <= now())
                   OR (state='running' AND lease_until < now())
                ORDER BY available_at, product_id FOR UPDATE SKIP LOCKED LIMIT :limit
              ) UPDATE product_prechecks q SET state='running', attempts=q.attempts+1,
                lease_until=now()+interval '3 minutes', updated_at=now()
                FROM next WHERE q.product_id=next.product_id
                RETURNING q.product_id, q.revision, q.attempts"""), {"limit": limit}).mappings().all()
        return [dict(row) for row in rows]

    def enqueue(self, product_ids: list[str], allowed_groups=None) -> list[dict]:
        """Queue saved packages through the collector-owned durable queue.

        Bumping the queue revision also invalidates an in-flight claim.  Its
        eventual completion update is then rejected by ``complete`` instead
        of replacing the result requested by the user most recently.
        """
        if not product_ids:
            return []
        with self.engine.begin() as conn:
            scope, params = group_scope_sql(allowed_groups)
            permitted = ("WITH permitted AS (SELECT product_id FROM products WHERE product_id=ANY(CAST(:ids AS text[])) "
                         "AND uu_json IS NOT NULL" + scope + " FOR SHARE) "
                         "INSERT INTO product_prechecks (product_id) SELECT product_id FROM permitted"
                         if allowed_groups is not None else
                         "INSERT INTO product_prechecks (product_id) SELECT product_id FROM products "
                         "WHERE product_id=ANY(CAST(:ids AS text[])) AND uu_json IS NOT NULL")
            rows = conn.execute(text(permitted + """
                ON CONFLICT (product_id) DO UPDATE SET
                  revision=product_prechecks.revision+1, state='pending', attempts=0,
                  available_at=now(), lease_until=NULL, result=NULL, last_error=NULL, updated_at=now()
                RETURNING product_id, revision, state, updated_at"""),
                {"ids": product_ids, **params}).mappings().all()
        return [{"productId": row["product_id"], "revision": row["revision"],
                 "state": row["state"], "result": None, "error": None,
                 "updatedAt": row["updated_at"]} for row in rows]

    def complete(self, claim: dict, result: dict) -> bool:
        if self.group_rules is not None:
            try:
                with self.group_rules.snapshot() as config:
                    return self._complete(claim, result, config)
            except RulesUnavailable:
                # A settings failure must not invent a routing decision or
                # prevent the product's actual validation result being saved.
                log.warning("自动分组规则读取失败；商品未自动移动")
                result = {**result, "groupRoutingError": "自动分组规则读取失败"}
        return self._complete(claim, result, GroupRules())

    def _complete(self, claim: dict, result: dict, config: GroupRules) -> bool:
        # A product edit locks the product before the precheck row via the
        # collector trigger. Take the same lock order when a rule may move it.
        eligible = any(rule.enabled for rule in config.rules) and present_result(result).get("status") in {
            "ready", "needs_completion", "needs_category"}
        with self.engine.begin() as conn:
            target = None
            if eligible:
                product = conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:product_id FOR UPDATE"),
                                       claim).first()
                if product is not None:
                    protected = False
                    if self.workflow_store is not None:
                        try:
                            workflow_config = self.workflow_store.config()
                            workflow = self.workflow_store.read([claim["product_id"]]).get(claim["product_id"])
                            manual = str(workflow_config.manualGroupId) if workflow_config.manualGroupId else None
                            tracked_groups = set()
                            if workflow:
                                if workflow.get("status") == "routing":
                                    pending = workflow.get("pendingMove") or {}
                                    tracked_groups.update((pending.get("sourceGroupId"), pending.get("targetGroupId")))
                                elif workflow.get("status") == "manual":
                                    tracked_groups.add(workflow.get("manualGroupId"))
                                elif workflow.get("status") == "conflict":
                                    tracked_groups.add(workflow.get("conflictGroupId"))
                                else:
                                    tracked_groups.add(workflow.get("stageGroupId"))
                            protected = bool(manual and product[0] == manual) or product[0] in tracked_groups
                        except Exception:
                            # Never move potentially in-progress/manual work if
                            # its service-owned state cannot be checked.
                            protected = True
                            result = {**result, "groupRoutingError": "AI 处理状态暂不可用"}
                    if not protected:
                        target = destination(config, product[0], present_result(result)["status"])
                if target and target != "ungrouped":
                    exists = conn.execute(text("SELECT group_id FROM product_groups WHERE group_id::text=:target FOR KEY SHARE"),
                                          {"target": target}).first()
                    if exists is None:
                        target = None
                        result = {**result, "groupRoutingError": "自动分组目标不存在"}
            if target:
                result = {**result, "groupRoutingMoved": True}
            done = conn.execute(text("""UPDATE product_prechecks SET state='done', result=CAST(:result AS jsonb),
                lease_until=NULL, last_error=NULL, updated_at=now()
                WHERE product_id=:product_id AND revision=:revision AND attempts=:attempts AND state='running'"""),
                {**claim, "result": json.dumps(result, ensure_ascii=False)}).rowcount
            if done and target:
                conn.execute(text("UPDATE products SET group_id=CAST(:target AS uuid) WHERE product_id=:product_id"),
                             {"product_id": claim["product_id"], "target": None if target == "ungrouped" else target})
        return bool(done)

    def wait_for_worker(self, claim: dict) -> bool:
        """Wait for a pushed result; reclaim only if it has not arrived."""
        with self.engine.begin() as conn:
            changed = conn.execute(text("""UPDATE product_prechecks SET state='running',
                lease_until=now()+interval '3 minutes', last_error=:waiting, updated_at=now()
                WHERE product_id=:product_id AND revision=:revision AND attempts=:attempts AND state='running'"""),
                {**claim, "waiting": _WAITING_WORKER_RESULT}).rowcount
        return bool(changed)

    def claim_worker_result(self, product_id: str, revision: int, receipt: dict) -> tuple[str, dict | None]:
        """Fence stale or duplicate Worker deliveries using the existing queue row."""
        with self.engine.begin() as conn:
            row = conn.execute(text("""SELECT revision, state, result FROM product_prechecks
                WHERE product_id=:product_id FOR UPDATE"""), {"product_id": product_id}).mappings().first()
            if row is None or row["revision"] != revision:
                return "stale", None
            if row["state"] == "done":
                current = row["result"] if isinstance(row["result"], dict) else {}
                return ("duplicate" if current.get("_worker_receipt") == receipt else "conflict"), None
            if row["state"] not in ("pending", "running"):
                return "conflict", None
            claim = conn.execute(text("""UPDATE product_prechecks SET state='running', attempts=attempts+1,
                lease_until=now()+interval '3 minutes', last_error=:waiting, updated_at=now()
                WHERE product_id=:product_id AND revision=:revision
                RETURNING product_id, revision, attempts"""),
                {"product_id": product_id, "revision": revision, "waiting": _WAITING_WORKER_RESULT}).mappings().one()
        return "claimed", dict(claim)

    def defer_worker(self, claim: dict, *, running: bool = False, waiting_result: bool = False,
                     unavailable: bool = False) -> bool:
        """Release a claim while awaiting its idempotently keyed central task."""
        if waiting_result and not running:
            raise ValueError("A pending Worker result must remain running")
        if unavailable and running:
            raise ValueError("An unavailable Worker must remain pending")
        # Devices can be offline for hours. Slow down repeated failed dispatches
        # while retaining a bounded delay for automatic recovery.
        delay = (min(300, 15 * (2 ** min(max(claim["attempts"] - 1, 0), 5)))
                 if unavailable else 30 if waiting_result else 5)
        with self.engine.begin() as conn:
            updated = conn.execute(text("""UPDATE product_prechecks SET
                state=CASE WHEN :running THEN 'running' ELSE 'pending' END,
                available_at=now()+(:delay * interval '1 second'),
                lease_until=CASE WHEN :running THEN now()+(:delay * interval '1 second') ELSE NULL END, result=NULL,
                last_error=:waiting, updated_at=now()
                WHERE product_id=:product_id AND revision=:revision AND attempts=:attempts
                  AND state='running'"""), {**claim, "running": running, "delay": delay,
                                             "waiting": (_WAITING_WORKER_RESULT if waiting_result else
                                                         _WAITING_WORKER_DEVICE if unavailable else None)}).rowcount
        return bool(updated)

    def retry(self, claim: dict) -> None:
        # Keep platform/session errors out of logs and persisted data. Attempts are
        # retried with backoff so a temporarily unavailable shop does not lose a package.
        delay = min(1800, 30 * (2 ** min(claim["attempts"] - 1, 6)))
        with self.engine.begin() as conn:
            conn.execute(text("""UPDATE product_prechecks SET state='pending', result=NULL,
                available_at=now()+(:delay * interval '1 second'), lease_until=NULL,
                last_error='预检暂不可用，将自动重试', updated_at=now()
                WHERE product_id=:product_id AND revision=:revision AND attempts=:attempts AND state='running'"""),
                {**claim, "delay": delay})

    def results(self, product_ids: list[str], allowed_groups=None) -> list[dict]:
        if not product_ids:
            return []
        with self.engine.connect() as conn:
            scope, params = group_scope_sql(allowed_groups, "p")
            statement = ("""SELECT q.product_id, q.revision, q.state, q.result, q.last_error, q.updated_at
                FROM product_prechecks q JOIN products p ON p.product_id=q.product_id
                WHERE q.product_id=ANY(CAST(:ids AS text[]))""" + scope if allowed_groups is not None else
                """SELECT product_id, revision, state, result, last_error, updated_at FROM product_prechecks
                   WHERE product_id=ANY(CAST(:ids AS text[]))""")
            rows = conn.execute(text(statement),
                {"ids": product_ids, **params}).mappings().all()
        records = []
        for row in rows:
            waiting = row["state"] == "running" and row["last_error"] == _WAITING_WORKER_RESULT
            waiting_device = row["state"] in ("pending", "running") and row["last_error"] == _WAITING_WORKER_DEVICE
            record = {"productId": row["product_id"], "revision": row["revision"],
                      "state": row["state"], "result": present_result(row["result"]),
                      "error": None if waiting or waiting_device else row["last_error"], "updatedAt": row["updated_at"]}
            if waiting:
                record["waitingForWorker"] = True
            if waiting_device:
                record["waitingForDevice"] = True
            records.append(record)
        return records
