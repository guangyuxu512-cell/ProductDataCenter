"""Dispatch product work and verify direct Worker results with the control center."""

import json
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from app.core.config import Settings, workstation_device_ids


_PREFIX = "/internal/applications/v1"
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_EXECUTOR_DIRECTORY_BYTES = 2 * 1024 * 1024
_MAX_WORKER_RESPONSE_BYTES = 4 * 1024 * 1024 + 16 * 1024
_WORKER_PRECHECKS = f"{_PREFIX}/worker-prechecks"


class CentralConnectionError(Exception):
    """A safe, non-sensitive error suitable for logs and connection status."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class CentralShop(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    shop_id: UUID
    display_name: str
    platform: str
    session_status: str | None


class CentralDeviceShop(BaseModel):
    """Non-sensitive device/shop identity for product-owned scheduling."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    device_id: UUID
    local_shop_id: str = Field(min_length=1, max_length=160)
    platform_shop_id: str = Field(min_length=1, max_length=160)
    shop_id: UUID
    display_name: str = Field(min_length=1, max_length=200)
    platform: Literal["douyin"]
    session_status: Literal["valid", "captured"]
    session_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    worker_version: str = Field(min_length=1, max_length=64)
    capability_version: str = Field(min_length=1, max_length=64)


class CentralPrecheckExecutorShop(BaseModel):
    """Versioned non-sensitive directory; does not alter the legacy model."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    device_id: UUID
    local_shop_id: str = Field(min_length=1, max_length=160)
    platform_shop_id: str = Field(min_length=1, max_length=160)
    shop_id: UUID
    display_name: str = Field(min_length=1, max_length=200)
    platform: Literal["douyin"]
    session_status: Literal["valid", "captured"]
    session_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    executor_kind: Literal["worker", "workstation"]
    executor_version: str = Field(min_length=1, max_length=64)
    capability_version: str = Field(min_length=1, max_length=64)
    instance_id: UUID | None = None
    generation: int | None = Field(default=None, strict=True, ge=1, le=9007199254740991)

    @model_validator(mode="after")
    def check_instance(self):
        if self.executor_kind == "workstation":
            if self.instance_id is None or self.generation is None:
                raise ValueError("workstation instance is required")
        elif self.instance_id is not None or self.generation is not None:
            raise ValueError("legacy executor cannot have a workstation instance")
        return self


class CentralWorkerPrecheckTicket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: UUID
    status: Literal["pending", "running", "success", "failed", "lost"]


class CentralWorkerPrecheckState(CentralWorkerPrecheckTicket):
    result: dict[str, Any] | None = Field(default=None, repr=False)
    error_code: str | None = None
    error_message: str | None = Field(default=None, repr=False)


class CentralWorkerDeliveryContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: UUID
    client_id: str
    product_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(gt=0)
    device_id: UUID
    category_id: str = Field(pattern=r"^[0-9]{1,32}$")
    operation: Literal["schema", "tree", "search", "predict"] = "schema"
    local_shop_id: str = Field(min_length=1, max_length=160)
    platform_shop_id: str = Field(min_length=1, max_length=160)
    session_retry_supported: bool = False
    platform_retry_supported: bool = Field(default=False, strict=True)
    superseded: bool = False
    receipt_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class CentralApplicationClient:
    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None):
        self._settings = settings
        self._transport = transport

    def list_shops(self) -> list[CentralShop]:
        if not getattr(self._settings, "native_workstation_precheck_enabled", False):
            payload = self._get(f"{_WORKER_PRECHECKS}/shops")
            try:
                return TypeAdapter(list[CentralShop]).validate_python(payload)
            except ValidationError:
                raise CentralConnectionError("invalid_response") from None
        try:
            devices = workstation_device_ids(self._settings)
        except ValueError:
            raise CentralConnectionError("invalid_configuration") from None
        found: dict[UUID, CentralShop] = {}
        def add(row):
            item = CentralShop(shop_id=row.shop_id, display_name=row.display_name,
                               platform=row.platform, session_status=row.session_status)
            previous = found.get(item.shop_id)
            if previous is None or item.session_status == "valid":
                found[item.shop_id] = item
        if getattr(self._settings, "worker_precheck_enabled", False):
            for row in self.list_device_shops():
                if row.device_id not in devices:
                    add(row)
        for device_id in sorted(devices, key=str):
            for row in self.list_precheck_executor_shops(device_id, "workstation"):
                if row.device_id != device_id or row.executor_kind != "workstation":
                    raise CentralConnectionError("invalid_response")
                add(row)
        return sorted(found.values(), key=lambda item: str(item.shop_id))

    def list_device_shops(self) -> list[CentralDeviceShop]:
        payload = self._request("GET", f"{_WORKER_PRECHECKS}/device-shops", require_no_store=True)
        try:
            return TypeAdapter(list[CentralDeviceShop]).validate_python(payload)
        except ValidationError:
            raise CentralConnectionError("invalid_response") from None

    def list_precheck_executor_shops(self, device_id: UUID, executor_kind: Literal["worker", "workstation"]) -> list[CentralPrecheckExecutorShop]:
        if not isinstance(device_id, UUID) or executor_kind not in {"worker", "workstation"}:
            raise ValueError("invalid executor scope")
        payload = self._request("GET", f"{_PREFIX}/workstations/precheck-device-shops?device_id={device_id}"
                                f"&executor_kind={executor_kind}", require_no_store=True,
                                max_response_bytes=_MAX_EXECUTOR_DIRECTORY_BYTES)
        try:
            return TypeAdapter(list[CentralPrecheckExecutorShop]).validate_python(payload)
        except ValidationError:
            raise CentralConnectionError("invalid_response") from None

    def legacy_prechecks_inflight(self) -> int:
        """Do not overlap product-owned dispatch with the former task queue."""
        payload = self._request("GET", f"{_WORKER_PRECHECKS}/inflight", require_no_store=True)
        if (not isinstance(payload, dict) or set(payload) != {"count"}
                or type(payload["count"]) is not int or payload["count"] < 0):
            raise CentralConnectionError("invalid_response")
        return payload["count"]

    def authenticate_worker(self, device_id: UUID, token: str) -> None:
        """Confirm only the existing device identity; no task data goes to center."""
        self._authenticate_device(device_id, token, workstation=False)

    def authenticate_workstation(self, device_id: UUID, token: str) -> None:
        """Authenticate the native executor without the retired Worker route."""
        self._authenticate_device(device_id, token, workstation=True)

    def _authenticate_device(self, device_id: UUID, token: str, *, workstation: bool) -> None:
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
            raise CentralConnectionError("worker_denied")
        base_url, _, _ = self._connection()
        try:
            with httpx.Client(base_url=base_url, timeout=8.0, verify=True, follow_redirects=False,
                              trust_env=False, transport=self._transport) as client:
                headers = {"Authorization": f"Bearer {token}", "Cache-Control": "no-store"}
                if workstation:
                    headers["X-Device-ID"] = str(device_id)
                path = "/api/v1/workstations/identity" if workstation else "/api/v1/worker/provisioning"
                response = client.get(path, headers=headers)
            if response.status_code in (401, 403, 404):
                raise CentralConnectionError("worker_denied")
            if response.status_code != 200:
                raise CentralConnectionError("upstream_unavailable")
            if "no-store" not in response.headers.get("cache-control", "").lower():
                raise CentralConnectionError("invalid_response")
            payload = response.json()
            if (not isinstance(payload, dict) or str(payload.get("device_id")) != str(device_id)
                    or payload.get("device_enabled") is not True):
                raise CentralConnectionError("worker_denied")
        except CentralConnectionError:
            raise
        except (httpx.HTTPError, OSError, ValueError):
            raise CentralConnectionError("upstream_unavailable") from None

    def submit_worker_precheck(self, claim: dict, category_id: str, title: str, *,
                               delivery: Literal["central", "product"] = "central",
                               operation: Literal["schema", "tree", "search", "predict"] = "schema",
                               image_url: str | None = None, shop_id: UUID | None = None,
                               full_category_tree: bool = False,
                               require_schema_metadata: bool = False,
                               require_schema_hints: bool = False,
                               require_schema_unit_rules: bool = False,
                               retry: dict | None = None) -> CentralWorkerPrecheckTicket:
        body = {"kind": "douyin.category_schema",
                "context": {"product_id": claim["product_id"], "revision": claim["revision"],
                            "attempt": claim["attempts"]},
                "input": {"category_id": category_id, "title": title}}
        if operation != "schema":
            body["input"]["operation"] = operation
        if full_category_tree:
            if operation != "tree":
                raise ValueError("full_category_tree is only valid for tree lookups")
            body["input"]["full_category_tree"] = True
        if require_schema_metadata:
            if operation != "schema":
                raise ValueError("require_schema_metadata is only valid for schema lookups")
            body["input"]["require_schema_metadata"] = True
        if require_schema_hints:
            if operation != "schema":
                raise ValueError("require_schema_hints is only valid for schema lookups")
            body["input"]["require_schema_hints"] = True
        if require_schema_unit_rules:
            if operation != "schema":
                raise ValueError("require_schema_unit_rules is only valid for schema lookups")
            body["input"]["require_schema_unit_rules"] = True
        if image_url is not None:
            body["input"]["image_url"] = image_url
        if shop_id is not None:
            body["input"]["shop_id"] = str(shop_id)
        if delivery == "product":
            body["delivery"] = delivery
        if retry is not None:
            if delivery != "product":
                raise ValueError("platform retry requires direct product delivery")
            body["retry"] = retry
        payload = self._request("POST", _WORKER_PRECHECKS, body=body, success_status=202)
        try:
            return CentralWorkerPrecheckTicket.model_validate(payload)
        except ValidationError:
            raise CentralConnectionError("invalid_response") from None

    def read_worker_precheck(self, task_id: UUID) -> CentralWorkerPrecheckState:
        payload = self._request("GET", f"{_WORKER_PRECHECKS}/{task_id}",
                                max_response_bytes=_MAX_WORKER_RESPONSE_BYTES, timeout=30.0)
        try:
            state = CentralWorkerPrecheckState.model_validate(payload)
        except ValidationError:
            raise CentralConnectionError("invalid_response") from None
        if state.task_id != task_id:
            raise CentralConnectionError("invalid_response")
        return state

    def worker_delivery_context(self, task_id: UUID, device_id: UUID, worker_token: str) -> CentralWorkerDeliveryContext:
        path = f"/api/v1/worker/tasks/{task_id}/precheck-delivery-context"
        try:
            payload = self._request("GET", path, require_no_store=True,
                                    worker_credentials=(device_id, worker_token), protocol_v4=True)
        except CentralConnectionError as error:
            # A v3 center rejects unknown protocol 4 for a superseded receipt.
            # A genuinely unauthorized device is still rejected by v3.
            if error.reason != "worker_denied":
                raise
            payload = None
        # A legacy center treats the unknown protocol as v1. Request v3 again
        # before trusting operation identity or enabling any new retry behavior.
        if not isinstance(payload, dict) or "platform_retry_supported" not in payload:
            payload = self._request("GET", path,
                                    require_no_store=True, worker_credentials=(device_id, worker_token),
                                    protocol_v3=True)
        try:
            context = CentralWorkerDeliveryContext.model_validate(payload)
        except ValidationError:
            raise CentralConnectionError("invalid_response") from None
        if (context.task_id != task_id or context.device_id != device_id
                or context.client_id != self._settings.central_application_id):
            raise CentralConnectionError("invalid_response")
        return context

    def _connection(self) -> tuple[str, str, str]:
        settings = self._settings
        if settings.central_application_enabled is None:
            raise CentralConnectionError("invalid_configuration")
        if not settings.central_application_enabled:
            raise CentralConnectionError("not_configured")
        base_url = settings.central_application_base_url or ""
        client_id = settings.central_application_id
        token_file = settings.central_application_token_file
        try:
            parsed = urlsplit(base_url)
            # Accessing .port also rejects malformed and out-of-range ports.
            _ = parsed.port
        except ValueError:
            raise CentralConnectionError("invalid_configuration") from None
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", client_id)
            or token_file is None
        ):
            raise CentralConnectionError("invalid_configuration")
        token = self._read_token(token_file)
        # Separate application credentials from the existing product/RPA keys.
        try:
            if token in (settings.configured_token(), settings.configured_rpa_token()):
                raise CentralConnectionError("invalid_configuration")
        except OSError:
            raise CentralConnectionError("invalid_configuration") from None
        return base_url.rstrip("/"), client_id, token

    @staticmethod
    def _read_token(path: Path) -> str:
        try:
            with path.open("r", encoding="ascii") as token_file:
                content = token_file.read(1025)
        except (OSError, UnicodeError):
            raise CentralConnectionError("invalid_configuration") from None
        if len(content) > 1024:
            raise CentralConnectionError("invalid_configuration")
        value = content.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", value):
            raise CentralConnectionError("invalid_configuration")
        return value

    def _get(self, path: str, *, require_no_store: bool = False):
        return self._request("GET", path, require_no_store=require_no_store)

    def _request(self, method: str, path: str, *, body: dict | None = None,
                 require_no_store: bool = False, success_status: int = 200,
                 max_response_bytes: int = _MAX_RESPONSE_BYTES, timeout: float = 8.0,
                 worker_credentials: tuple[UUID, str] | None = None, protocol_v2: bool = False,
                 protocol_v3: bool = False, protocol_v4: bool = False):
        base_url, client_id, token = self._connection()
        try:
            with httpx.Client(
                base_url=base_url, timeout=timeout, verify=True,
                follow_redirects=False, trust_env=False, transport=self._transport,
            ) as client:
                options: dict[str, Any] = {"headers": {
                    "X-Application-ID": client_id, "Authorization": f"Bearer {token}",
                    "Cache-Control": "no-store"}}
                if worker_credentials is not None:
                    device_id, worker_token = worker_credentials
                    options["headers"] = {"X-Device-ID": str(device_id),
                                          "Authorization": f"Bearer {worker_token}",
                                          "Cache-Control": "no-store"}
                if protocol_v2 or protocol_v3 or protocol_v4:
                    options["headers"]["X-Precheck-Protocol"] = "4" if protocol_v4 else "3" if protocol_v3 else "2"
                if body is not None:
                    options["json"] = body
                with client.stream(method, path, **options) as response:
                    if worker_credentials is not None and response.status_code in (401, 403, 404):
                        raise CentralConnectionError("worker_denied")
                    if response.status_code in (401, 403):
                        raise CentralConnectionError("authentication_failed")
                    if response.status_code == 409 and path.startswith(_WORKER_PRECHECKS):
                        error_body = bytearray()
                        for chunk in response.iter_bytes():
                            error_body.extend(chunk)
                            if len(error_body) > 4096:
                                break
                        try:
                            error = json.loads(error_body) if len(error_body) <= 4096 else None
                        except (UnicodeError, ValueError):
                            error = None
                        if isinstance(error, dict) and error.get("code") == "PRECHECK_PLATFORM_RETRY_EXHAUSTED":
                            raise CentralConnectionError("platform_retry_exhausted")
                        raise CentralConnectionError("idempotency_conflict")
                    if response.status_code != success_status:
                        raise CentralConnectionError("upstream_unavailable")
                    if require_no_store and "no-store" not in response.headers.get("cache-control", "").lower():
                        raise CentralConnectionError("invalid_response")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > max_response_bytes:
                            raise CentralConnectionError("invalid_response")
            try:
                return json.loads(body)
            except (UnicodeError, ValueError):
                raise CentralConnectionError("invalid_response") from None
        except CentralConnectionError:
            raise
        except (httpx.HTTPError, OSError):
            raise CentralConnectionError("upstream_unavailable") from None


def eligible_douyin_shops(shops: list[CentralShop]) -> list[CentralShop]:
    """Use saved Session status as a candidate, not proof of platform login."""
    return [shop for shop in shops if shop.platform == "douyin" and shop.session_status in {"captured", "valid"}]
