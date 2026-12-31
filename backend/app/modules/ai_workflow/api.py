"""AI product-stage API. Listing is deliberately not part of this workflow."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.core.database.session import get_database_engine
from app.core.security.access import require_api_access, require_group_writes, require_permission, require_product_writes
from app.core.security.scoped_tokens import Principal
from app.modules.products.schemas import ProductIds
from ..listing_closure.store import ClosureError
from . import ledger
from .service import WorkflowError, WorkflowService, _actor, _listing_group
from .group_status import GroupStatusService, validate_actor
from .reporting import _safe_text
from .store import WorkflowConfig, WorkflowConfigConflict, WorkflowStore, WorkflowStoreUnavailable

router = APIRouter(prefix="/api/v1/ai-workflow", tags=["ai-product-workflow"],
                   dependencies=[Depends(require_api_access)])
Actor = Annotated[Principal, Depends(require_api_access)]


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    productId: str = Field(min_length=8, max_length=128,
                           pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    groupId: UUID | None
    attemptId: UUID


Kind = Annotated[str, Field(pattern=r"^pl_[0-9a-f]{32}$")]


class Start(Claim):
    groupId: UUID | None = None
    kind: Kind | None = None
    previousTaskId: UUID | None = None


class Progress(Claim):
    groupId: UUID | None = None
    step: str | None = None


class Result(Claim):
    groupId: UUID | None = None
    decision: str | None = None
    reasonCode: Literal["system", "network", "missing_data", "rule", "rejected", "verify", "expired",
                        "unconfirmed", "conflict"] | None = None
    outcome: Literal["failed", "paused", "review", "completed"]
    reason: str = Field(default="", max_length=1000)
    nextGroupId: UUID | None = None
    expectedVersion: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class Resume(BaseModel):
    model_config = ConfigDict(extra="forbid")
    productId: str = Field(min_length=8, max_length=128,
                           pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    destination: str = Field(default="origin", max_length=36)


class GroupStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    eventId: UUID
    groupId: UUID
    actorId: str = Field(min_length=1, max_length=128)
    actorName: str | None = Field(default=None, min_length=1, max_length=80)
    status: Literal["working", "waiting", "paused", "idle", "offline", "unknown", "completed", "failed"]
    ttlSeconds: int = Field(default=120, strict=True, ge=30, le=3600)

    @field_validator("actorId", "actorName")
    @classmethod
    def valid_actor(cls, value: str | None, info: ValidationInfo) -> str | None:
        if info.field_name == "actorName" and value is not None and _safe_text(value, limit=80) is None:
            raise ValueError("AI 名称无效")
        return validate_actor(value)


def _store() -> WorkflowStore:
    settings = get_settings()
    return WorkflowStore(settings.configured_ai_workflow(), reporting_enabled=settings.reporting_enabled,
                         ledger_source=settings.listing_ledger_source if settings.ai_ledger_token_file else None)


def _service() -> WorkflowService:
    return WorkflowService(get_database_engine(), _store())


def _write_authority(principal: Principal, *, move: bool = False) -> None:
    if not principal.has("product.update"):
        raise HTTPException(403, "AI 处理需要编辑商品权限")
    if move:
        require_group_writes()
        if not principal.has("group.assign"):
            raise HTTPException(403, "没有调整分组权限")


def _manage_authority(principal: Principal) -> None:
    if principal.groups is not None or not all(principal.has(p) for p in
            ("group.read", "group.assign", "precheck.group_rules")):
        raise HTTPException(403, "当前 Token 无权管理 AI 处理规则")


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except WorkflowError as error:
        raise HTTPException(error.status, str(error)) from None
    except ClosureError as error:
        messages = {403: "商品库记账来源未授权", 409: "任务名称、版本或请求编号有冲突，请回读原记录",
                    422: "请核对任务名称、步骤和完成标准"}
        raise HTTPException(error.status if error.status in messages else 503,
                            messages.get(error.status, "任务账本暂不可用，请按原编号核对")) from None
    except WorkflowConfigConflict:
        raise HTTPException(409, "规则已被其他操作修改，请刷新后重试") from None
    except WorkflowStoreUnavailable:
        raise HTTPException(503, "AI 处理记录暂不可用") from None


@router.get("/config")
def read_config(principal: Actor):
    _manage_authority(principal)
    return _call(_store().config)


@router.put("/config", dependencies=[Depends(require_group_writes)])
def save_config(body: WorkflowConfig, principal: Actor):
    if get_settings().ai_ledger_token_file:
        raise HTTPException(409, "任务进度由统一账本记录，分组仅用于分类")
    _manage_authority(principal)
    ids = {str(x) for x in body.excludedGroupIds}
    if body.manualGroupId:
        ids.add(str(body.manualGroupId))
    if ids:
        with get_database_engine().connect() as conn:
            found = dict(conn.execute(text("SELECT group_id::text,group_name FROM product_groups "
                                           "WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                                      {"ids": list(ids)}).all())
        if set(found) != ids:
            raise HTTPException(400, "选择的分组不存在，请刷新后重新选择")
        if body.manualGroupId and _listing_group(found[str(body.manualGroupId)]):
            raise HTTPException(400, "上架分组不能作为待人工处理分组")
    return _call(_store().save_config, body)


@router.post("/query", dependencies=[Depends(require_permission("product.read"))])
def query(body: ProductIds, principal: Actor):
    return {"items": _call(_service().query, body.productIds, principal)}


@router.post("/group-status", dependencies=[Depends(require_permission("group.read")),
                                             Depends(require_permission("ai.group_status.write"))])
def report_group_status(body: GroupStatus, principal: Actor):
    # Explicitly accepting a status always initializes its durable outbox;
    # network reporting may be disabled or temporarily unavailable.
    store = WorkflowStore(get_settings().configured_ai_workflow(), reporting_enabled=True)
    service = GroupStatusService(get_database_engine(), store)
    try:
        return _call(service.accept, event_id=str(body.eventId), group_id=str(body.groupId), actor_id=body.actorId,
                     actor_name=body.actorName, status=body.status, ttl_seconds=body.ttlSeconds, principal=principal)
    except SQLAlchemyError:
        raise HTTPException(503, "商品分组暂不可用") from None


@router.get("/group-status", dependencies=[Depends(require_permission("group.read")),
                                            Depends(require_permission("ai.group_status.write"))])
def read_group_status(principal: Actor, groupId: UUID, actorId: str = Query(min_length=1, max_length=128)):
    try:
        validate_actor(actorId)
    except ValueError:
        raise HTTPException(422, "AI 标识无效") from None
    store = WorkflowStore(get_settings().configured_ai_workflow(), reporting_enabled=True)
    return _call(GroupStatusService(None, store).read,
                 group_id=str(groupId), actor_id=actorId, principal=principal)


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    eventId: UUID
    label: str = Field(min_length=1, max_length=64)
    completion: str = Field(min_length=1, max_length=500)
    steps: list[str] = Field(default=["work", "verify"], min_length=1, max_length=32)
    outcomes: list[str] = Field(default=["verified"], min_length=1, max_length=16)


class EditDefinition(Definition):
    expectedVersion: int = Field(strict=True, ge=1)


def _catalog(principal, kind=None):
    settings = get_settings()
    result = _call(ledger.remote, settings, "GET", "/types", params={"kind": kind} if kind else {})
    if result.get("source") != settings.listing_ledger_source:
        raise HTTPException(503, "任务类型来源不一致")
    return result


@router.get("/types", dependencies=[Depends(require_permission("product.read"))])
def types(principal: Actor, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return _catalog(principal)


def _define(body, principal, kind=None):
    _write_authority(principal)
    data = dict(body.model_dump(mode="json"), actorRef=ledger.digest(_actor(principal)))
    return _call(ledger.remote, get_settings(), "PUT" if kind else "POST",
                 "/types/" + kind if kind else "/types", json=data)


@router.post("/types", dependencies=[Depends(require_product_writes), Depends(require_permission("product.read"))])
def define(body: Definition, principal: Actor):
    return _define(body, principal)


@router.put("/types/{kind}", dependencies=[Depends(require_product_writes), Depends(require_permission("product.read"))])
def edit(kind: Kind, body: EditDefinition, principal: Actor):
    return _define(body, principal, kind)


@router.get("/ledger", dependencies=[Depends(require_permission("product.read"))])
def ledger_read(principal: Actor, productId: str, response: Response, kind: Kind | None = None,
                offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    service = _service()
    _call(service.location, productId, principal)
    settings = get_settings()
    response.headers["Cache-Control"] = "no-store"
    params = dict(source=settings.listing_ledger_source, objectId=productId, offset=offset, limit=limit)
    if kind:
        params["kind"] = kind
    result = _call(ledger.remote, settings, "GET", "", params=params)
    if any(row.get("origin") != "product-ai" or row.get("source") != params["source"]
           or row.get("objectId") != productId for row in result["items"]):
        raise HTTPException(503, "账本回读来源不匹配")
    return {**result, "currentGroupId": _call(service.location, productId, principal)}


def _observed(request, body, result):
    if result.get("taskId"):
        request.state.log_context = dict(ledger_task_id=result["taskId"], attempt_id=str(body.attemptId),
                                         object_type="product", object_id=body.productId)
    return result


@router.post("/claim", dependencies=[Depends(require_product_writes)])
def claim(body: Start, principal: Actor, request: Request):
    _write_authority(principal, move=not body.kind)
    service = _service()
    rule = None
    if body.kind:
        if not principal.has("product.read"):
            raise HTTPException(403, "需要读取商品权限")
        # A reply can disappear during an outage. Do not refetch a definition for an open round.
        if not service.store.ledger_source:
            raise HTTPException(503, "商品库任务账本未启用")
        held = _call(service.held, body.productId, body.kind, principal)
        if held:
            rule = dict(kind=body.kind, pinnedTaskId=held["taskId"])
        else:
            rule = next((r for r in _catalog(principal, body.kind)["items"] if r["kind"] == body.kind), None)
        if not rule:
            raise HTTPException(404, "请核对商品库任务类型")
    elif body.previousTaskId or "groupId" not in body.model_fields_set:
        raise HTTPException(422, "请选择任务类型或按原协议传入分组")
    return _observed(request, body, _call(service.claim, body.productId, str(body.groupId) if body.groupId else None,
                     str(body.attemptId), principal, rule=rule, previous=str(body.previousTaskId) if body.previousTaskId else None,
                     check_group=not body.kind))


@router.post("/heartbeat", dependencies=[Depends(require_product_writes)])
def heartbeat(body: Progress, principal: Actor, request: Request):
    _write_authority(principal)
    return _observed(request, body, _call(_service().heartbeat, body.productId, str(body.attemptId), principal, body.step))


@router.post("/result", dependencies=[Depends(require_product_writes)])
def result(body: Result, principal: Actor, request: Request):
    _write_authority(principal, move=bool(body.nextGroupId) or not get_settings().ai_ledger_token_file)
    if body.outcome != "completed" and body.nextGroupId is not None:
        raise HTTPException(422, "只有处理完成时可以选择下一分组")
    if body.outcome == "completed" and body.expectedVersion is None:
        raise HTTPException(422, "确认完成时请提供保存后的商品版本")
    return _observed(request, body, _call(_service().finish, body.productId, str(body.attemptId), body.outcome, body.reason,
                     str(body.nextGroupId) if body.nextGroupId else None, principal, body.expectedVersion,
                     body.decision, body.reasonCode))


@router.post("/resume", dependencies=[Depends(require_product_writes)])
def resume(body: Resume, principal: Actor):
    _write_authority(principal, move=True)
    if body.destination not in {"origin", "ungrouped"}:
        try:
            UUID(body.destination)
        except ValueError:
            raise HTTPException(422, "目标分组无效") from None
    return _call(_service().resume, body.productId, body.destination, principal)
