"""AI product-stage API. Listing is deliberately not part of this workflow."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.config import get_settings
from app.core.database.session import get_database_engine
from app.core.security.access import require_api_access, require_group_writes, require_permission, require_product_writes
from app.core.security.scoped_tokens import Principal
from app.modules.products.schemas import ProductIds
from .service import WorkflowError, WorkflowService, _listing_group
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


class Result(Claim):
    outcome: Literal["failed", "paused", "completed"]
    reason: str = Field(default="", max_length=1000)
    nextGroupId: UUID | None = None
    expectedVersion: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class Resume(BaseModel):
    model_config = ConfigDict(extra="forbid")
    productId: str = Field(min_length=8, max_length=128,
                           pattern=r"(?i)^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$")
    destination: str = Field(default="origin", max_length=36)


def _store() -> WorkflowStore:
    settings = get_settings()
    return WorkflowStore(settings.configured_ai_workflow(), reporting_enabled=settings.reporting_enabled)


def _service() -> WorkflowService:
    return WorkflowService(get_database_engine(), _store())


def _write_authority(principal: Principal) -> None:
    if not principal.has("product.update") or not principal.has("group.assign"):
        raise HTTPException(403, "AI 处理需要编辑商品和调整分组权限")


def _manage_authority(principal: Principal) -> None:
    if principal.groups is not None or not all(principal.has(p) for p in
            ("group.read", "group.assign", "precheck.group_rules")):
        raise HTTPException(403, "当前 Token 无权管理 AI 处理规则")


def _call(fn, *args):
    try:
        return fn(*args)
    except WorkflowError as error:
        raise HTTPException(error.status, str(error)) from None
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


@router.post("/claim", dependencies=[Depends(require_group_writes), Depends(require_product_writes)])
def claim(body: Claim, principal: Actor):
    _write_authority(principal)
    return _call(_service().claim, body.productId, str(body.groupId) if body.groupId else None,
                 str(body.attemptId), principal)


@router.post("/heartbeat", dependencies=[Depends(require_group_writes), Depends(require_product_writes)])
def heartbeat(body: Claim, principal: Actor):
    _write_authority(principal)
    return _call(_service().heartbeat, body.productId, str(body.attemptId), principal)


@router.post("/result", dependencies=[Depends(require_group_writes), Depends(require_product_writes)])
def result(body: Result, principal: Actor):
    _write_authority(principal)
    if body.outcome != "completed" and body.nextGroupId is not None:
        raise HTTPException(422, "只有处理完成时可以选择下一分组")
    if body.outcome == "completed" and body.expectedVersion is None:
        raise HTTPException(422, "确认完成时请提供保存后的商品版本")
    return _call(_service().finish, body.productId, str(body.attemptId), body.outcome, body.reason,
                 str(body.nextGroupId) if body.nextGroupId else None, principal, body.expectedVersion)


@router.post("/resume", dependencies=[Depends(require_group_writes), Depends(require_product_writes)])
def resume(body: Resume, principal: Actor):
    _write_authority(principal)
    if body.destination not in {"origin", "ungrouped"}:
        try:
            UUID(body.destination)
        except ValueError:
            raise HTTPException(422, "目标分组无效") from None
    return _call(_service().resume, body.productId, body.destination, principal)
