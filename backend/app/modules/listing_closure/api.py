"""Scoped API for registering batches and inspecting their current state."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials

from app.core.config import get_settings
from app.core.database.session import get_database_engine
from app.core.security.unified_access import require_listing_window
from app.core.security.access import bearer, require_api_access, require_group_writes, require_permission
from app.core.security.scoped_tokens import Principal
from app.modules.products.schemas import ProductIds
from .schemas import Batch, MoveRetry, Retry, Rules
from .service import ClosureService
from .store import ClosureError, ClosureStore

router = APIRouter(prefix="/api/v1/listing-closure", tags=["listing-closure"],
                   dependencies=[Depends(require_api_access)])
Actor = Annotated[Principal, Depends(require_api_access)]


def _service():
    settings = get_settings()
    return ClosureService(get_database_engine(), ClosureStore(settings.configured_listing_closure()), settings.listing_closure_library_base_url, categories_only=bool(settings.ai_ledger_token_file))


def _call(function, *args):
    try:
        return function(*args)
    except ClosureError as error:
        raise HTTPException(error.status, str(error)) from None


def _plan_authority(principal: Actor):
    if not get_settings().ai_ledger_token_file and not principal.has("group.assign"):
        raise HTTPException(403, "旧流程需要调整分组权限")


def _active():
    if not get_settings().listing_closure_enabled:
        raise HTTPException(503, "逐店上架闭环尚未启用")


@router.get("/rules", dependencies=[Depends(require_permission("listing.manage"))])
def read_rules(principal: Actor):
    if principal.groups is not None:
        raise HTTPException(403, "受分组限制的 Token 无权管理上架规则")
    return _call(_service().store.rules)


@router.get("/health", dependencies=[Depends(require_permission("listing.manage"))])
def read_health(principal: Actor):
    if principal.groups is not None:
        raise HTTPException(403, "受分组限制的 Token 无权查看闭环运行状态")
    return _call(_service().store.health)


@router.put("/rules", dependencies=[Depends(require_group_writes), Depends(require_permission("listing.manage")),
                                    Depends(require_permission("group.assign"))])
def save_rules(body: Rules, principal: Actor):
    if get_settings().ai_ledger_token_file:
        raise HTTPException(409, "任务进度由统一账本记录，分组仅用于分类")
    return _call(_service().save_rules, body, principal)


@router.post("/batches", dependencies=[Depends(require_permission("listing.plan")),
                                       Depends(require_permission("product.read")), Depends(_plan_authority)])
def register_batch(body: Batch, principal: Actor):
    _active()
    return _call(_service().register, body, principal)


@router.get("/batches/{batch_id}", dependencies=[Depends(require_permission("listing.read")),
                                                 Depends(require_permission("product.read"))])
def read_batch(batch_id: UUID, principal: Actor):
    return _call(_service().read, str(batch_id), principal)


@router.post("/query", dependencies=[Depends(require_permission("listing.read")), Depends(require_permission("product.read"))])
def query_products(body: ProductIds, principal: Actor,
                   shopId: str | None = Query(None, pattern=r"^[1-9][0-9]{0,31}$")):
    return {"items": _call(_service().query, body.productIds, principal, shopId)}


@router.post("/shop-history", dependencies=[Depends(require_permission("listing.read")),
                                             Depends(require_permission("product.read"))])
def shop_history(body: ProductIds, principal: Actor, request: Request,
                 credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer)],
                 windowId: str = Query(pattern=r"^[0-9a-f]{32}$"),
                 shopId: str = Query(pattern=r"^[1-9][0-9]{0,31}$")):
    if not principal.master:
        if not credentials or not credentials.credentials.startswith("syai_"):
            raise HTTPException(403, "请使用具有上架窗口权限的统一授权")
        require_listing_window(credentials.credentials, principal, windowId)
    consumer = getattr(request.app.state, "listing_consumer", None)
    if not consumer:
        raise HTTPException(503, "逐店上架记录暂不可用")
    return {"shopId": shopId, "items": _call(consumer.service.shop_history, consumer, body.productIds,
                                             principal, windowId, shopId)}


@router.post("/identities", dependencies=[Depends(require_permission("listing.read")), Depends(require_permission("product.read"))])
def product_identities(body: ProductIds, principal: Actor):
    return {"items": _call(_service().identities, body.productIds, principal)}


@router.post("/retries", dependencies=[Depends(require_permission("listing.plan")),
                                       Depends(require_permission("product.read")), Depends(_plan_authority)])
def prepare_retry(body: Retry, principal: Actor):
    _active()
    return _call(_service().retry, body, principal)


@router.post("/moves/retry", dependencies=[Depends(require_group_writes), Depends(require_permission("listing.manage")),
                                           Depends(require_permission("product.read")), Depends(require_permission("group.assign"))])
def retry_move(body: MoveRetry, principal: Actor):
    _active()
    return _call(_service().retry_move, body, principal)
