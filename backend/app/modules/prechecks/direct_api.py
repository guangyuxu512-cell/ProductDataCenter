"""Product-owned, device-authenticated precheck execution endpoints."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings, precheck_execution_enabled, targeted_device_ids, workstation_device_ids
from app.core.database.session import get_database_engine
from app.modules.central.client import CentralApplicationClient, CentralConnectionError
from app.modules.category_lookup.worker_lookup import receive_lookup_result
from .direct_store import DirectTaskConflict, DirectTaskStore, DirectTaskUnavailable
from .queue import PrecheckQueue
from .runner import PrecheckRunner
from .worker_delivery import MAX_BODY, WorkerDelivery


router = APIRouter(prefix="/api/v1/direct-precheck-worker", tags=["direct-precheck-worker"])
workstation_router = APIRouter(prefix="/api/v1/direct-precheck-workstation", tags=["direct-precheck-workstation"])
_LOOKUP = re.compile(r"^lookup:[0-9a-f]{32}$")
_prune_lock = threading.Lock()
_next_prune = 0.0


def _prune_if_due(store: DirectTaskStore) -> None:
    global _next_prune
    now = time.monotonic()
    with _prune_lock:
        if now < _next_prune:
            return
        store.prune_completed()
        _next_prune = now + 60


def _identity(authorization: str | None, device: str | None) -> tuple[UUID, str, str]:
    if not authorization or not authorization.startswith("Bearer ") or not device:
        raise HTTPException(401, "设备未授权")
    token = authorization[7:]
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise HTTPException(401, "设备未授权")
    try:
        device_id = UUID(device)
    except ValueError:
        raise HTTPException(401, "设备未授权") from None
    return device_id, token, hashlib.sha256(token.encode("utf-8")).hexdigest()


def _enabled(*, require_claim: bool = False, workstation: bool = False):
    settings = get_settings()
    claim_enabled = (settings.native_workstation_precheck_enabled if workstation else settings.direct_worker_precheck_enabled)
    if require_claim and not claim_enabled:
        raise HTTPException(404, "接口不存在")
    if not precheck_execution_enabled(settings) or settings.category_cache_file is None:
        raise HTTPException(503, "预检服务暂不可用")
    return settings


def _attempt(value: str | None) -> int:
    if not value or not re.fullmatch(r"[1-9][0-9]{0,8}", value):
        raise HTTPException(422, "任务尝试次数无效")
    return int(value)


def _claim(device: UUID, token: str, digest: str, *, executor_kind: str = "worker",
           instance_id: UUID | None = None, generation: int | None = None):
    settings = _enabled(require_claim=True, workstation=executor_kind == "workstation")
    if settings.direct_worker_precheck_drain:
        return None
    central = CentralApplicationClient(settings)
    try:
        if executor_kind == "workstation":
            central.authenticate_workstation(device, token)
        else:
            central.authenticate_worker(device, token)
        # A single device is assigned to one executor for new work. Existing
        # leases and exact-byte receipts stay valid throughout the transition.
        try:
            switched = device in workstation_device_ids(settings)
            targeted_only = not switched and device in targeted_device_ids(settings)
        except ValueError:
            raise HTTPException(503, "设备预检配置无效") from None
        if (switched or targeted_only) != (executor_kind == "workstation"):
            return None
        # Old tasks can still be in flight while a new image is rolled out.
        # Leave new product-owned jobs queued until those tasks are settled.
        if (executor_kind != "workstation" or not settings.direct_workstation_legacy_queue_drained) and central.legacy_prechecks_inflight():
            return None
        if executor_kind == "workstation":
            shops = [item.model_dump(mode="json") for item in central.list_precheck_executor_shops(device, "workstation")
                     if item.executor_kind == "workstation" and item.device_id == device
                     and item.instance_id == instance_id and item.generation == generation
                     and item.session_revision is not None]
        else:
            shops = [item.model_dump(mode="json") for item in central.list_device_shops()]
    except CentralConnectionError as error:
        raise HTTPException(403 if error.reason == "worker_denied" else 503,
                            "设备未授权" if error.reason == "worker_denied" else "设备状态暂不可用") from None
    store = DirectTaskStore(settings.category_cache_file)
    _prune_if_due(store)
    for _ in range(10):
        assignment = ({"executor_kind": "workstation", "instance_id": str(instance_id), "generation": generation,
                       "targeted_only": targeted_only}
                      if executor_kind == "workstation" else {})
        task = store.claim(device_id=str(device), credential_hash=digest, shops=shops, **assignment)
        if task is None:
            return None
        if not _LOOKUP.fullmatch(task["product_id"]):
            rows = PrecheckQueue(get_database_engine()).results([task["product_id"]])
            if not rows or rows[0]["revision"] != task["revision"] or rows[0]["state"] == "done":
                store.finish(task["task_id"], device_id=str(device), credential_hash=digest,
                             attempt=task["attempt"], digest="0" * 64, apply_result=lambda _: False)
                continue
        values = dict(task["params"])
        # The executing device must construct the same tree query before it
        # asks the independent signer; older devices safely ignore this field.
        if task["operation"] == "tree":
            values["full_category_tree"] = bool(values.get("full_category_tree", False))
        else:
            values.pop("full_category_tree", None)
        values.pop("require_schema_metadata", None)
        values.pop("require_schema_hints", None)
        values.pop("require_schema_unit_rules", None)
        values.update({"local_shop_id": task["local_shop_id"], "platform_shop_id": task["platform_shop_id"]})
        if executor_kind == "workstation":
            values["session_revision"] = task["session_revision"]
        if task["operation"] != "schema":
            values["operation"] = task["operation"]
        return {"task_id": task["task_id"], "skill_id": "douyin.category_schema", "input": values,
                "lease_until": datetime.fromtimestamp(task["lease_until"], timezone.utc).isoformat(),
                "local_shops": [{"local_shop_id": task["local_shop_id"], "platform": "douyin",
                                  "platform_shop_id": task["platform_shop_id"]}],
                "assets": [], "result_delivery": "product_direct", "direct_attempt": task["attempt"]}
    return None


@router.post("/claim")
async def claim(response: Response, authorization: str | None = Header(default=None),
                device: str | None = Header(default=None, alias="X-Device-ID")):
    _enabled(require_claim=True)
    device_id, token, digest = _identity(authorization, device)
    response.headers["Cache-Control"] = "no-store"
    try:
        task = await run_in_threadpool(_claim, device_id, token, digest)
    except DirectTaskUnavailable:
        raise HTTPException(503, "预检队列暂不可用") from None
    return task if task else Response(status_code=204, headers={"Cache-Control": "no-store"})


@workstation_router.post("/claim")
async def workstation_claim(response: Response, authorization: str | None = Header(default=None),
                            device: str | None = Header(default=None, alias="X-Device-ID"),
                            instance: str | None = Header(default=None, alias="X-Precheck-Instance"),
                            generation: str | None = Header(default=None, alias="X-Precheck-Generation")):
    _enabled(require_claim=True, workstation=True)
    device_id, token, digest = _identity(authorization, device)
    try:
        instance_id = UUID(instance or "")
    except ValueError:
        raise HTTPException(422, "设备预检实例无效") from None
    if not generation or not re.fullmatch(r"[1-9][0-9]{0,15}", generation) or int(generation) > 9007199254740991:
        raise HTTPException(422, "设备预检代次无效")
    response.headers["Cache-Control"] = "no-store"
    try:
        task = await run_in_threadpool(_claim, device_id, token, digest, executor_kind="workstation",
                                       instance_id=instance_id, generation=int(generation))
    except DirectTaskUnavailable:
        raise HTTPException(503, "预检队列暂不可用") from None
    return task if task else Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/{task_id}/renew")
@workstation_router.post("/{task_id}/renew")
async def renew(task_id: UUID, response: Response, authorization: str | None = Header(default=None),
                device: str | None = Header(default=None, alias="X-Device-ID"),
                attempt: str | None = Header(default=None, alias="X-Precheck-Attempt")):
    settings = _enabled()
    device_id, _, digest = _identity(authorization, device)
    response.headers["Cache-Control"] = "no-store"
    try:
        expiry = await run_in_threadpool(DirectTaskStore(settings.category_cache_file).renew,
            str(task_id), device_id=str(device_id), credential_hash=digest, attempt=_attempt(attempt))
    except DirectTaskConflict:
        raise HTTPException(409, "任务已失效") from None
    except DirectTaskUnavailable:
        raise HTTPException(503, "预检队列暂不可用") from None
    return {"lease_until": datetime.fromtimestamp(expiry, timezone.utc).isoformat()}


async def _body(request: Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > limit:
            raise HTTPException(413, "请求过大")
    return bytes(data)


def _validate_result(task: dict, terminal: WorkerDelivery):
    value = terminal.result
    if value is None:
        if terminal.status == "success":
            raise ValueError("missing result")
        return
    expected = {"kind": "douyin.category_schema", "category_id": task["params"]["category_id"],
                "device_id": task["device_id"], "local_shop_id": task["local_shop_id"],
                "platform_shop_id": task["platform_shop_id"]}
    if task["operation"] != "schema":
        expected["operation"] = task["operation"]
    if any(value.get(key) != expected_value for key, expected_value in expected.items()):
        raise ValueError("result identity mismatch")


def _receive(task_id: UUID, device: UUID, credential_hash: str, attempt: int, body: bytes):
    settings = _enabled()
    try:
        terminal = WorkerDelivery.model_validate_json(body)
    except (ValueError, ValidationError):
        raise HTTPException(422, "预检结果无效") from None
    store = DirectTaskStore(settings.category_cache_file)
    digest = hashlib.sha256(body).hexdigest()
    try:
        previous = store.acknowledged(str(task_id), device_id=str(device), credential_hash=credential_hash,
                                      attempt=attempt, digest=digest)
        if previous is not None:
            return {"task_id": str(task_id), "accepted": previous}
        task = store.current(str(task_id), device_id=str(device), credential_hash=credential_hash,
                             attempt=attempt, allow_done=True)
        _validate_result(task, terminal)
        result = terminal.result or {}
        retry = None
        if terminal.status == "failed" and result.get("error_stage") == "session":
            if terminal.error_code == result.get("safe_error_code") == "SHOP_SESSION_EXPIRED":
                retry = "session"
            elif terminal.error_code == result.get("safe_error_code") == "RPA_SESSION_UNAVAILABLE":
                retry = "unavailable"
        if (terminal.status == "failed" and terminal.error_code == "SIGNER_UNAVAILABLE"
                and result.get("error_stage") == "signer"
                and result.get("safe_error_code") == "SIGNER_UNAVAILABLE"):
            retry = "signer"
        if (terminal.status == "failed" and terminal.error_code == "PLATFORM_BUSINESS_REJECTED"
                and result.get("error_stage") == "platform"
                and result.get("safe_error_code") == "PLATFORM_BUSINESS_REJECTED"
                and result.get("platform_code") in (10004, "10004")):
            retry = "platform"
        if _LOOKUP.fullmatch(task["product_id"]) and task.get("requested_shop"):
            # An interactive lookup tied to a specific shop must retain its
            # original error contract instead of waiting for another shop.
            retry = None

        def apply(item):
            context = SimpleNamespace(task_id=task_id, product_id=item["product_id"], revision=item["revision"],
                device_id=device, category_id=item["params"]["category_id"], operation=item["operation"],
                local_shop_id=item["local_shop_id"], platform_shop_id=item["platform_shop_id"],
                session_retry_supported=False, platform_retry_supported=False)
            if _LOOKUP.fullmatch(context.product_id):
                context.requested_device = item.get("requested_device")
                receive_lookup_result(settings, context, terminal, digest)
                return True
            if not settings.auto_precheck_enabled:
                raise RuntimeError("automatic precheck disabled")
            return PrecheckRunner(get_database_engine(), settings).accept_worker_delivery(context, terminal, digest, body=body)

        accepted = store.finish(str(task_id), device_id=str(device), credential_hash=credential_hash,
                                attempt=attempt, digest=digest, apply_result=apply, retry_kind=retry)
    except (DirectTaskConflict, ValueError):
        raise HTTPException(409, "预检结果与任务不一致") from None
    except Exception:
        raise HTTPException(503, "预检结果暂未保存") from None
    return {"task_id": str(task_id), "accepted": accepted}


@router.post("/{task_id}/result")
@workstation_router.post("/{task_id}/result")
async def result(task_id: UUID, request: Request, response: Response, authorization: str | None = Header(default=None),
                 device: str | None = Header(default=None, alias="X-Device-ID"),
                 attempt: str | None = Header(default=None, alias="X-Precheck-Attempt")):
    _enabled()
    device_id, _, digest = _identity(authorization, device)
    body = await _body(request, MAX_BODY)
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(_receive, task_id, device_id, digest, _attempt(attempt), body)
