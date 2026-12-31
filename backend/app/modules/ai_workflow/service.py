"""Product attempts follow tasks across category changes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
from uuid import uuid4

from sqlalchemy import text

from app.core.security.scoped_tokens import Principal
from app.modules.products.queries import group_scope_sql
from . import ledger
from .store import WorkflowStore
from .reporting import result_event, work_event

LEASE = timedelta(minutes=30)


class WorkflowError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp() -> str:
    return now().isoformat(timespec="seconds")


def clean_reason(value: str) -> str:
    value = " ".join(value.split())
    value = re.sub(r"https?://\S+", "[链接已隐藏]", value, flags=re.I)
    value = re.sub(r"pdc_[A-Za-z0-9_-]+|Bearer\s+\S+", "[凭据已隐藏]", value, flags=re.I)
    return re.sub(r"\b(?:cookie|token|authorization)\s*[:=]\s*\S+", "[凭据已隐藏]", value, flags=re.I)[:500]


def _actor(principal: Principal) -> str:
    return principal.token_id or "legacy-admin"


def _group_allowed(principal: Principal, group_id: str | None) -> None:
    if principal.groups is not None and (group_id or "ungrouped") not in principal.groups:
        raise WorkflowError(403, "当前 Token 无权访问目标分组")


def _owner(state: dict, principal: Principal) -> None:
    if not principal.master and state.get("actor") != _actor(principal):
        raise WorkflowError(403, "该处理任务由其他 Token 领取")


def _new_state(product: dict, history: list | None = None, heads=None) -> dict:
    return {"productId": product["product_id"], "stageGroupId": product["group_id"],
            "stageGroupName": product["group_name"] or "未分组", "status": "pending",
            "failureCount": 0, "failureReason": "", "lastFailureAt": None,
            "attemptId": None, "actor": None, "leaseUntil": None, "pendingMove": None,
            "manualGroupId": None, "history": history or [], "updatedAt": timestamp(),
            **({"ledgerHeads": heads} if heads else {})}


def _event(state: dict, kind: str, attempt_id: str | None, reason: str = "") -> None:
    task = ledger.head(state)
    state.setdefault("history", []).append({"type": kind, "attemptId": attempt_id,
        **({"kind": task["kind"], "label": task.get("label", ""), "taskId": task["taskId"]} if task else {}),
        "groupId": state.get("stageGroupId"), "groupName": state.get("stageGroupName"),
        "reason": reason, "at": timestamp(), "actor": state.get("actor")})


def public_state(state: dict) -> dict:
    result = {k: state.get(k) for k in ("productId", "stageGroupId", "stageGroupName", "status", "failureCount",
                                        "failureReason", "lastFailureAt", "leaseUntil", "manualGroupId", "updatedAt")}
    result["routingError"] = state.get("routingError") or None
    if "legacyReview" in state:
        result["legacyReview"] = state["legacyReview"]
    result["history"] = [{k: v for k, v in item.items() if k not in {"actor", "attemptId"}}
                         for item in state.get("history", [])]
    if state.get("ledgerHeads"):
        result.update(ledger.fields(state))
        result["ledgerTasks"] = list(ledger.tasks(state, now()))
    return result


def _follow(state, product):
    # The live category is used for permissions and display only.
    state.update(stageGroupId=product["group_id"], stageGroupName=product["group_name"] or "未分组")


class WorkflowService:
    def __init__(self, engine, store: WorkflowStore):
        self.engine = engine
        self.store = store

    @staticmethod
    def _product(conn, product_id: str, principal: Principal | None = None, lock: bool = True) -> dict | None:
        scope, params = group_scope_sql(principal.groups if principal else None, "p")
        query = ("SELECT p.product_id,p.source_product_id,p.group_id::text AS group_id,g.group_name,p.uu_json::text AS package FROM products p "
                 "LEFT JOIN product_groups g ON g.group_id=p.group_id "
                 "WHERE p.product_id=:id" + scope + (" FOR UPDATE OF p" if lock else ""))
        row = conn.execute(text(query), {"id": product_id, **params}).mappings().first()
        return dict(row) if row else None

    def query(self, ids: list[str], principal: Principal) -> list[dict]:
        if not ids:
            return []
        scope, params = group_scope_sql(principal.groups, "p")
        with self.engine.connect() as conn:
            rows = conn.execute(text("SELECT p.product_id,p.group_id::text AS group_id,g.group_name FROM products p "
                "LEFT JOIN product_groups g ON g.group_id=p.group_id WHERE p.product_id=ANY(CAST(:ids AS text[]))" + scope),
                {"ids": ids, **params}).mappings().all()
        records = self.store.read([row["product_id"] for row in rows])
        result = []
        for row in rows:
            state = records.get(row["product_id"])
            projected = state or _new_state(row)
            _follow(projected, row)
            view = public_state(projected)
            if self.store.ledger_source:
                view["ledgerParticipation"] = "active"
                view.setdefault("ledgerTasks", [])
            result.append({**view, "participation": "active", "hasStageRecord": bool(projected.get("history") or projected["status"] != "pending"),
                           "autoRoutingEnabled": False})
        return result

    def review_counts(self, principal):
        ids = self.store.review_ids()
        scope, params = group_scope_sql(principal.groups, "p")
        with self.engine.connect() as conn:
            counts = dict(conn.execute(text(
                "SELECT COALESCE(p.group_id::text,'ungrouped'),count(*) FROM products p "
                "WHERE p.product_id=ANY(CAST(:ids AS text[]))" + scope + " GROUP BY p.group_id"),
                {"ids": ids, **params}).all()) if ids else {}
            ungrouped = conn.execute(text(
                "SELECT count(*) FROM products p WHERE p.group_id IS NULL" + scope), params).scalar_one()
        return dict(ungrouped=ungrouped, review=sum(counts.values()),
                    byGroup=counts if principal.has("group.read") else {})

    def location(self, product_id, principal):
        scope, params = group_scope_sql(principal.groups, "p")
        with self.engine.connect() as conn:
            row = conn.execute(text("SELECT p.group_id::text FROM products p WHERE p.product_id=:id" + scope),
                               {"id": product_id, **params}).first()
        if row is None:
            raise WorkflowError(404, "商品不存在或无权访问")
        return row[0]

    def held(self, product_id, kind, principal):
        self.location(product_id, principal)
        state = self.store.read([product_id]).get(product_id, {})
        held = state.get("ledgerHeads", {}).get(kind)
        if held and held["state"] in ("running", "retry", "review") and held["source"] == self.store.ledger_source:
            return held

    def claim(self, product_id: str, expected_group: str | None, attempt_id: str, principal: Principal, *,
              rule: dict | None = None, previous: str | None = None, check_group: bool = True) -> dict:
        with self.engine.begin() as conn:
            product = self._product(conn, product_id, principal)
            if not product:
                raise WorkflowError(404, "商品不存在或无权访问")
            if check_group and product["group_id"] != expected_group:
                raise WorkflowError(409, "商品分组已变化，请重新读取")
            if product["package"] is None:
                raise WorkflowError(409, "商品缺少数据包，无法开始处理")
            version = hashlib.sha256(product["package"].encode("utf-8")).hexdigest()
            with self.store.transaction() as db:
                state = self.store.get_locked(db, product_id) or _new_state(product)
                _follow(state, product)
                if state["status"] in {"manual", "conflict", "routing"}:
                    if not rule:
                        raise WorkflowError(409, "旧任务待核实，请在待人工中确认原记录")
                    state["legacyReview"] = state.get("routingError") or state.get("failureReason") or "请核对旧任务"
                if rule and (ledger.head(state) or state["status"] != "running"):
                    if any(v["kind"] != rule["kind"] and v["attemptId"] == attempt_id
                           for v in state.get("ledgerHeads", {}).values()):
                        raise WorkflowError(409, "领取编号已用于其他任务类型")
                    ledger.focus(state, rule["kind"])
                if state.get("status") == "running":
                    expiry = datetime.fromisoformat(state["leaseUntil"])
                    if expiry > now():
                        if state.get("attemptId") == attempt_id:
                            _owner(state, principal)
                            item = ledger.head(state)
                            if (rule or {}).get("kind") != state.get("ledgerKind") or (
                                    item and item.get("claimPreviousId") != previous):
                                raise WorkflowError(409, "相同领取编号的任务内容不一致")
                            return {**public_state(state), "attemptId": attempt_id, "version": version}
                        raise WorkflowError(409, "商品正在由其他处理任务使用")
                    if state.get("attemptId") == attempt_id:
                        raise WorkflowError(409, "处理任务已过期，请使用新的任务编号")
                    if self.store.reporting_enabled or state.get("reportTaskId"):
                        self.store.enqueue_locked(db, work_event(state, product, state["attemptId"], "waiting"), force=True)
                    _event(state, "expired", state.get("attemptId"), "处理任务超时，未计为商品失败")
                if not rule and (any(not t.get("automatic") for t in state.get("ledgerHeads", {}).values())
                                 or state.get("status") == "completed"):
                    raise WorkflowError(409, "请按任务类型回读原记录，移组不会创建新任务")
                if any(event.get("attemptId") == attempt_id and event.get("type") in {"failed", "paused", "review", "completed", "expired"}
                       for event in state.get("history", [])):
                    raise WorkflowError(409, "此处理任务已经结束，请使用新的任务编号")
                if rule:
                    if not self.store.ledger_source:
                        raise WorkflowError(503, "商品库任务账本未启用")
                    ledger.start(state, rule, self.store.ledger_source, previous, attempt_id)
                else:
                    state.pop("ledgerKind", None)
                state.update(status="running", attemptId=attempt_id, actor=_actor(principal),
                             leaseUntil=(now() + LEASE).isoformat(timespec="seconds"), updatedAt=timestamp())
                ledger.observe(db, state, "running")
                # A report is still per attempt, never per group.
                if self.store.reporting_enabled:
                    item = ledger.head(state)
                    state.update(reportTaskId=item["taskId"] if item and item["sequence"] == 1 else str(uuid4()),
                                 reportStateSequence=0)
                    self.store.enqueue_locked(db, work_event(state, product, attempt_id, "working"))
                else:
                    state.pop("reportTaskId", None)
                    state.pop("reportStateSequence", None)
                _event(state, "claimed", attempt_id)
                self.store.put_locked(db, state)
        return {**public_state(state), "attemptId": attempt_id, "version": version}

    def heartbeat(self, product_id: str, attempt_id: str, principal: Principal, step: str | None = None) -> dict:
        with self.engine.begin() as conn:
            product = self._product(conn, product_id, principal)
            if not product:
                raise WorkflowError(404, "商品不存在或无权访问")
            with self.store.transaction() as db:
                state = self.store.get_locked(db, product_id)
                self._check_running(state, product, attempt_id, principal)
                item = ledger.head(state)
                if step is not None and not item:
                    raise WorkflowError(422, "仅已指定类型的任务可上报步骤")
                previous_lease = state.get("leaseUntil")
                state["leaseUntil"] = (now() + LEASE).isoformat(timespec="seconds")
                state["updatedAt"] = timestamp()
                if item and (state["leaseUntil"] != previous_lease or step and item["step"] != step):
                    ledger.observe(db, state, "running", step=step)
                if (self.store.reporting_enabled or state.get("reportTaskId")) and state["leaseUntil"] != previous_lease:
                    self.store.enqueue_locked(db, work_event(state, product, attempt_id, "working"), force=True)
                self.store.put_locked(db, state)
        return {**public_state(state), "attemptId": attempt_id}

    @staticmethod
    def _check_running(state: dict | None, product: dict, attempt_id: str, principal: Principal) -> None:
        if state:
            ledger.select_attempt(state, attempt_id)
        if not state or state.get("status") != "running" or state.get("attemptId") != attempt_id:
            raise WorkflowError(409, "处理任务已结束或已被替换")
        _owner(state, principal)
        if ledger.head(state) and not principal.has("product.read"):
            raise WorkflowError(403, "需要读取商品权限")
        _follow(state, product)
        if datetime.fromisoformat(state["leaseUntil"]) <= now():
            raise WorkflowError(409, "处理任务已过期，请重新领取")

    def finish(self, product_id: str, attempt_id: str, outcome: str, reason: str,
               next_group: str | None, principal: Principal, expected_version: str | None = None,
               decision: str | None = None, reason_code: str | None = None) -> dict:
        receipt = {}
        signature = ledger.digest([product_id, attempt_id, outcome, reason, next_group, expected_version,
                                   decision, reason_code])
        with self.engine.begin() as conn:
            product = self._product(conn, product_id, principal)
            if not product:
                raise WorkflowError(404, "商品不存在或无权访问")
            with self.store.transaction() as db:
                state = self.store.get_locked(db, product_id)
                # A repeated report cannot consume an additional failure.
                duplicate = next((e for e in reversed((state or {}).get("history", []))
                                  if e.get("attemptId") == attempt_id and e.get("type") in {"failed", "paused", "review", "completed"}), None)
                if duplicate:
                    if not principal.master and duplicate.get("actor") != _actor(principal):
                        raise WorkflowError(403, "该处理任务由其他 Token 领取")
                    if duplicate["type"] != outcome:
                        raise WorkflowError(409, "该处理任务已经以其他结果结束")
                    if duplicate.get("ledger"):
                        if not principal.has("product.read"):
                            raise WorkflowError(403, "需要读取商品权限")
                        if duplicate["ledger"]["evidence"] != signature:
                            raise WorkflowError(409, "同一次处理已经收到不同的结果")
                        receipt = duplicate["ledger"]["receipt"]
                        if receipt["taskId"] != ledger.fields(state).get("taskId"):
                            # A delayed acknowledgement belongs to the original work, even
                            # while a different task is running for the same product.
                            receipt = dict(receipt, status=outcome, leaseUntil=None,
                                           failureReason=duplicate.get("reason", "") if outcome != "completed" else "")
                else:
                    self._check_running(state, product, attempt_id, principal)
                    report_attempt = self.store.reporting_enabled or bool(state.get("reportTaskId"))
                    if outcome == "completed":
                        version = hashlib.sha256((product["package"] or "").encode("utf-8")).hexdigest()
                        if not expected_version or version != expected_version:
                            raise WorkflowError(409, "商品内容已变化，请读取最新版本后确认完成")
                    reason = clean_reason(reason)
                    if outcome in {"failed", "paused", "review"} and not reason:
                        raise WorkflowError(422, "请填写失败原因")
                    item = ledger.head(state)
                    if (decision or reason_code or outcome == "review") and not item:
                        raise WorkflowError(422, "未指定任务类型")
                    if reason_code and outcome == "completed":
                        raise WorkflowError(422, "完成不能带失败原因分类")
                    state["updatedAt"] = timestamp()
                    if item:
                        stage = "retry" if outcome == "paused" else outcome
                        category = reason_code or {"paused": "system", "review": "verify", "failed": "missing_data"}.get(outcome)
                        ledger.observe(db, state, stage, outcome=decision, reason=category, evidence=signature)
                        receipt = ledger.fields(state)
                    _event(state, outcome, attempt_id, reason)
                    if receipt:
                        state["history"][-1]["ledger"] = dict(evidence=signature, receipt=receipt)
                    state.update(attemptId=None, leaseUntil=None)
                    if outcome in ("paused", "review"):
                        state.update(status=outcome, failureReason=reason)
                    elif outcome == "failed":
                        state.update(status="failed" if item else "pending", failureCount=state.get("failureCount", 0) + 1,
                                     failureReason=reason, lastFailureAt=timestamp())
                    else:
                        state.update(status="completed", failureCount=0, failureReason="", lastFailureAt=None)
                    if report_attempt:
                        # The legacy activity feed has no review state. Only the ledger owns the decision.
                        activity = "paused" if outcome == "review" else outcome
                        self.store.enqueue_locked(db, result_event(state, product, attempt_id, activity, routing=False), force=True)
                        self.store.enqueue_locked(db, work_event(state, product, attempt_id, activity), force=True)
                    self.store.put_locked(db, state)
        # Keep the old receipt fingerprint for idempotency, never route on nextGroupId.
        if next_group is not None:
            receipt = dict(receipt, groupMoveIgnored=True)
        return {**public_state(state), **receipt}

    def resume(self, product_id, principal, task_id=None, sequence=None, answer=""):
        """A human answer reopens precisely one review on its original task."""
        answer = clean_reason(answer)
        with self.engine.begin() as conn:
            product = self._product(conn, product_id, principal)
            if not product:
                raise WorkflowError(404, "商品不存在或无权访问")
            with self.store.transaction() as db:
                state = self.store.get_locked(db, product_id)
                if not state:
                    raise WorkflowError(409, "当前商品没有待人工任务")
                _follow(state, product)
                if task_id is None:
                    parked = "legacyReview" in state
                    if (not parked and state["status"] not in ("manual", "conflict", "routing")) or sequence is not None:
                        raise WorkflowError(409, "请核对待人工任务编号")
                    state.pop("legacyReview", None)
                    state.update(pendingMove=None, routingError=None, manualGroupId=None)
                    if not parked:
                        state.update(status="pending", failureCount=0, failureReason="", updatedAt=timestamp())
                    state["history"].append(dict(type="resumed", reason=answer, at=timestamp(), actor=_actor(principal),
                                                 groupName=state["stageGroupName"], groupId=state["stageGroupId"]))
                else:
                    if not answer or not sequence:
                        raise WorkflowError(422, "请填写处理意见并核对原任务版本")
                    item = next((entry for entry in state.get("ledgerHeads", {}).values()
                                 if entry["taskId"] == str(task_id)), None)
                    if not item or item["source"] != self.store.ledger_source:
                        raise WorkflowError(409, "请重新核对原任务")
                    if item.get("responseFor") == sequence and item.get("answer") == answer:
                        return public_state(state)
                    if item["state"] != "review" or item["sequence"] != sequence:
                        raise WorkflowError(409, "这条待人工记录已变化，请刷新后再处理")
                    ledger.focus(state, item["kind"])
                    # The centre requires a new attempt before a retry. Enqueue both
                    # observations atomically, without creating another ledger task.
                    attempt = str(uuid4())
                    state.update(actor=_actor(principal), attemptId=attempt, updatedAt=timestamp(),
                                 leaseUntil=(now() + LEASE).isoformat(timespec="seconds"))
                    item.update(answer=answer, responseFor=sequence)
                    ledger.observe(db, state, "running")
                    ledger.observe(db, state, "retry", reason="verify",
                                   evidence=ledger.digest([str(task_id), sequence, answer]))
                    _event(state, "resumed", attempt, answer)
                    state.update(status="paused", failureReason="", attemptId=None, leaseUntil=None)
                self.store.put_locked(db, state)
        return public_state(state)
