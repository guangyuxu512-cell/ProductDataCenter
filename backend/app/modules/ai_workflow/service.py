"""Product-stage attempts and crash-recoverable group handoffs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
from uuid import UUID, uuid4

from sqlalchemy import text

from app.core.security.scoped_tokens import Principal
from app.modules.products.queries import group_scope_sql
from . import ledger
from .store import WorkflowStore
from .reporting import ensure_task, move_context, result_event, routing_event, work_event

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


def _listing_group(name: str | None) -> bool:
    return bool(name and ("待上架" in name or "已上架" in name))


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
    result["history"] = [{k: v for k, v in item.items() if k not in {"actor", "attemptId"}}
                         for item in state.get("history", [])]
    if state.get("ledgerHeads"):
        result.update(ledger.fields(state))
        result["ledgerTasks"] = list(ledger.tasks(state, now()))
    return result


def _follow(state, product):
    """An explicitly typed task belongs to the product, even when its location changes."""
    if ledger.head(state) and state["status"] not in ("routing", "manual", "conflict"):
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

    @staticmethod
    def _destination(conn, group_id: str | None) -> str:
        if group_id is None:
            return "未分组"
        row = conn.execute(text("SELECT group_name FROM product_groups WHERE group_id=CAST(:id AS uuid) FOR KEY SHARE"),
                           {"id": group_id}).first()
        if not row:
            raise WorkflowError(409, "目标分组不存在，请重新设置")
        return row[0]

    @staticmethod
    def _begin_move(conn, db, store, product: dict, state: dict, target: str | None, kind: str) -> None:
        target_name = WorkflowService._destination(conn, target)
        state["status"] = "routing"
        state["pendingMove"] = {"sourceGroupId": product["group_id"], "targetGroupId": target,
                                "targetGroupName": target_name, "kind": kind}
        state["routingError"] = None
        state["updatedAt"] = timestamp()
        store.put_locked(db, state)
        conn.execute(text("UPDATE products SET group_id=CAST(:target AS uuid) WHERE product_id=:id"),
                     {"target": target, "id": product["product_id"]})

    def query(self, ids: list[str], principal: Principal) -> list[dict]:
        if not ids:
            return []
        scope, params = group_scope_sql(principal.groups, "p")
        with self.engine.connect() as conn:
            rows = conn.execute(text("SELECT p.product_id,p.group_id::text AS group_id,g.group_name FROM products p "
                "LEFT JOIN product_groups g ON g.group_id=p.group_id WHERE p.product_id=ANY(CAST(:ids AS text[]))" + scope),
                {"ids": ids, **params}).mappings().all()
        records = self.store.read([row["product_id"] for row in rows])
        config = self.store.config()
        excluded = {str(x) for x in config.excludedGroupIds}
        manual = str(config.manualGroupId) if config.manualGroupId else None
        result = []
        for row in rows:
            product = dict(row)
            # Exclusion controls new work and automatic routing, not whether
            # a person can see the product's previous processing records.
            is_excluded = not self.store.ledger_source and (product["group_id"] in excluded or _listing_group(product["group_name"]))
            state = records.get(product["product_id"])
            has_stage_record = state is not None
            if not state:
                state = _new_state(product)  # Read-only projection, no persisted work is created.
                if is_excluded:
                    state["status"] = "excluded"
                elif not self.store.ledger_source and manual is not None and product["group_id"] == manual:
                    state["status"] = "untracked"
            _follow(state, product)
            move = state.get("pendingMove") or {}
            if state.get("status") == "routing":
                valid_groups = {move.get("sourceGroupId"), move.get("targetGroupId")}
            elif state.get("status") == "manual":
                valid_groups = {state.get("manualGroupId")}
            elif state.get("status") == "conflict":
                valid_groups = {state.get("conflictGroupId")}
            else:
                valid_groups = {state.get("stageGroupId")}
            if product["group_id"] not in valid_groups:
                has_stage_record = False
                projected = _new_state(product, state.get("history", []), state.get("ledgerHeads"))
                projected["updatedAt"] = state.get("updatedAt")
                if is_excluded:
                    projected["status"] = "excluded"
                elif not self.store.ledger_source and manual is not None and product["group_id"] == manual:
                    projected["status"] = "untracked"
                state = projected
            elif (is_excluded and state.get("status") == "pending"
                    and not state.get("failureCount") and not state.get("failureReason")):
                # A completed handoff may have persisted an empty pending state
                # in a listing group. It is not available to claim there.
                state = {**state, "status": "excluded"}
            projected = public_state(state)
            if self.store.ledger_source:
                projected["ledgerParticipation"] = "active"
                projected.setdefault("ledgerTasks", [])
            result.append({**projected, "participation": "excluded" if is_excluded else "active",
                           "hasStageRecord": has_stage_record, "maxFailures": config.maxFailures,
                           "autoRoutingEnabled": config.enabled and not self.store.ledger_source})
        return result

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
                config = self.store.config_locked(db)
                manual = str(config.manualGroupId) if config.manualGroupId else None
                excluded = {str(x) for x in config.excludedGroupIds}
                if not self.store.ledger_source and product["group_id"] == manual and manual is not None:
                    raise WorkflowError(409, "待人工处理商品请先由人工恢复")
                if not self.store.ledger_source and (product["group_id"] in excluded or _listing_group(product["group_name"])):
                    raise WorkflowError(409, "此分组不属于前置 AI 处理流程")
                if config.enabled and not self.store.ledger_source:
                    _group_allowed(principal, manual)
                    self._destination(conn, manual)
                state = self.store.get_locked(db, product_id)
                if state and state.get("status") == "routing":
                    raise WorkflowError(409, "商品正在转组，请稍后重试")
                if state:
                    _follow(state, product)
                if not state or state.get("stageGroupId") != product["group_id"]:
                    state = _new_state(product, state.get("history", []) if state else None,
                                       state.get("ledgerHeads") if state else None)
                if rule and (ledger.head(state) or state["status"] != "running"):
                    if any(v["kind"] != rule["kind"] and v["attemptId"] == attempt_id
                           for v in state.get("ledgerHeads", {}).values()):
                        raise WorkflowError(409, "领取编号已用于其他任务类型")
                    ledger.focus(state, rule["kind"])
                if state.get("status") == "manual":
                    raise WorkflowError(409, "商品待人工处理，请先恢复")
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
                if not rule and state.get("status") == "completed":
                    raise WorkflowError(409, "本环节已完成，请先移动到下一环节")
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
        if state.get("stageGroupId") != product["group_id"]:
            raise WorkflowError(409, "商品分组已变化，请重新读取")
        if datetime.fromisoformat(state["leaseUntil"]) <= now():
            raise WorkflowError(409, "处理任务已过期，请重新领取")

    def finish(self, product_id: str, attempt_id: str, outcome: str, reason: str,
               next_group: str | None, principal: Principal, expected_version: str | None = None,
               decision: str | None = None, reason_code: str | None = None) -> dict:
        move = False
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
                    move = state.get("status") == "routing" and duplicate is state["history"][-1]
                else:
                    self._check_running(state, product, attempt_id, principal)
                    report_attempt = self.store.reporting_enabled or bool(state.get("reportTaskId"))
                    task_id = ensure_task(state, product_id, attempt_id) if report_attempt else None
                    if outcome == "completed":
                        version = hashlib.sha256((product["package"] or "").encode("utf-8")).hexdigest()
                        if not expected_version or version != expected_version:
                            raise WorkflowError(409, "商品内容已变化，请读取最新版本后确认完成")
                    config = self.store.config_locked(db)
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
                        excluded = {str(x) for x in config.excludedGroupIds}
                        if (not self.store.ledger_source and config.enabled and product["group_id"] not in excluded
                                and not _listing_group(product["group_name"])
                                and state["failureCount"] >= config.maxFailures):
                            target = str(config.manualGroupId)
                            _group_allowed(principal, target)
                            try:
                                self._begin_move(conn, db, self.store, product, state, target, "manual")
                            except WorkflowError:
                                # Preserve the third failure and retry when the
                                # selected destination becomes available.
                                state.update(status="routing", routingError="目标分组不存在，请检查设置",
                                    pendingMove={"sourceGroupId": product["group_id"], "targetGroupId": target,
                                                 "targetGroupName": "待人工处理", "kind": "manual"})
                            move = True
                    else:
                        state.update(status="completed", failureCount=0, failureReason="", lastFailureAt=None)
                        if next_group != product["group_id"] and next_group is not None:
                            _group_allowed(principal, next_group)
                            self._begin_move(conn, db, self.store, product, state, next_group, "advance")
                            move = True
                    if report_attempt:
                        if move:
                            state["pendingMove"]["reporting"] = move_context(product, attempt_id, task_id)
                        # The legacy activity feed has no review state. Only the ledger owns the decision.
                        activity = "paused" if outcome == "review" else outcome
                        self.store.enqueue_locked(db, result_event(state, product, attempt_id, activity, routing=move), force=True)
                        self.store.enqueue_locked(db, work_event(state, product, attempt_id, activity), force=True)
                    self.store.put_locked(db, state)
        if move:
            self.reconcile(product_id)
            state = self.store.read([product_id]).get(product_id, state)
        return {**public_state(state), **receipt}

    def resume(self, product_id: str, destination: str, principal: Principal) -> dict:
        with self.engine.begin() as conn:
            product = self._product(conn, product_id, principal)
            if not product:
                raise WorkflowError(404, "商品不存在或无权访问")
            with self.store.transaction() as db:
                state = self.store.get_locked(db, product_id)
                if not state or state.get("status") != "manual" or state.get("manualGroupId") != product["group_id"]:
                    raise WorkflowError(409, "商品不在待人工处理状态")
                target = state.get("stageGroupId") if destination == "origin" else None if destination == "ungrouped" else str(UUID(destination))
                _group_allowed(principal, target)
                if target == product["group_id"]:
                    raise WorkflowError(409, "请选择待人工分组以外的环节")
                _event(state, "resumed", None)
                self._begin_move(conn, db, self.store, product, state, target, "resume")
                if self.store.reporting_enabled:
                    # A human resume is not another AI attempt.
                    state["pendingMove"]["reporting"] = move_context(product, None, None)
                    self.store.put_locked(db, state)
        self.reconcile(product_id)
        return public_state(self.store.read([product_id])[product_id])

    def reconcile(self, product_id: str) -> bool:
        """Finish an interrupted cross-store move without moving a changed product.

        The intent is committed in SQLite before PostgreSQL commits. If the
        process dies between commits, a later pass safely applies or confirms
        only the recorded source-to-target transition.
        """
        moved = False
        with self.engine.begin() as conn:
            product = self._product(conn, product_id)
            with self.store.transaction() as db:
                state = self.store.get_locked(db, product_id)
                if not state or state.get("status") != "routing":
                    return False
                move = state.get("pendingMove") or {}
                report_context = move.get("reporting")
                if not product:
                    state.update(status="conflict", routingError="商品已不存在", updatedAt=timestamp())
                    if isinstance(report_context, dict):
                        self.store.enqueue_locked(db, routing_event(report_context, move.get("targetGroupId"),
                                                                    "failed", "product_missing"), force=True)
                elif product["group_id"] == move.get("targetGroupId"):
                    kind = move.get("kind")
                    if isinstance(report_context, dict):
                        # The target was read after PostgreSQL committed the move.
                        self.store.enqueue_locked(db, routing_event(report_context, move.get("targetGroupId"),
                                                                    "completed"), force=True)
                    if kind == "manual":
                        state.update(status="manual", manualGroupId=product["group_id"], pendingMove=None,
                                     routingError=None, updatedAt=timestamp())
                    else:
                        state = _new_state(product, state.get("history", []), state.get("ledgerHeads"))
                    moved = True
                elif product["group_id"] != move.get("sourceGroupId"):
                    state.update(status="conflict", conflictGroupId=product["group_id"],
                                 routingError="商品分组已变更，未自动覆盖", updatedAt=timestamp())
                    if isinstance(report_context, dict):
                        self.store.enqueue_locked(db, routing_event(report_context, move.get("targetGroupId"),
                                                                    "failed", "group_changed"), force=True)
                else:
                    try:
                        self._destination(conn, move.get("targetGroupId"))
                    except WorkflowError:
                        state.update(routingError="目标分组不存在，请检查设置", updatedAt=timestamp())
                    else:
                        conn.execute(text("UPDATE products SET group_id=CAST(:target AS uuid) WHERE product_id=:id"),
                                     {"target": move.get("targetGroupId"), "id": product_id})
                        moved = True
                self.store.put_locked(db, state)
        if moved and state.get("status") == "routing":
            return self.reconcile(product_id)
        return moved
