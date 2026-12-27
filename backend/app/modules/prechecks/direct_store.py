"""Durable, lease-fenced execution queue for direct RPA prechecks.

Uses namespaced records in the already deployed product runtime SQLite store;
it does not add tables to, or change, the collector-owned PostgreSQL schema.
The queue accepts task metadata only. Cookie and other credentials never enter it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from app.modules.category_lookup.cache import CacheUnavailable, CategoryCache


PENDING = "direct_precheck_pending_v1"
RUNNING = "direct_precheck_running_v1"
DONE = "direct_precheck_done_v1"
INDEX = "direct_precheck_index_v1"
IDENTITY = "direct_precheck_identity_v1"
RECEIPT = "direct_precheck_receipt_v1"
QUEUE = "queue"
MAX_DEVICE_SHOPS = 5
MAX_SHOP_TASKS = 3
_PENDING_QUERY = ("SELECT shop_id,cache_key,payload FROM category_cache WHERE kind=? AND shop_id=? "
                  "AND COALESCE(json_extract(payload,'$.not_before'),0)<=? "
                  "AND COALESCE(json_extract(payload,?),0)<=? ORDER BY cache_key LIMIT ?")
_FORBIDDEN = frozenset({"cookie", "cookies", "authorization", "password", "token", "secret",
                        "session", "session_data", "ms_token", "mstoken", "verify_fp", "verifyfp"})


class DirectTaskConflict(ValueError):
    pass


class DirectTaskUnavailable(RuntimeError):
    pass


def _safe(value):
    if isinstance(value, dict):
        if any(str(key).lower() in _FORBIDDEN for key in value):
            raise ValueError("task metadata contains credentials")
        for child in value.values():
            _safe(child)
    elif isinstance(value, list):
        for child in value:
            _safe(child)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _queue_shop(shop: str | None, device: str | None = None) -> str:
    # Use the existing indexed scope. Earlier executors know only "*" and bare shop UUIDs.
    return f"ws:{device}:{shop}" if device else shop or "*"


def _queue_key(task: dict) -> str:
    """An ordered key lets the existing SQLite primary index serve the queue."""
    micros = int(task["created_at"] * 1_000_000)
    if not 0 <= micros < 10**20:
        raise ValueError("invalid task creation time")
    return f"{micros:020d}:{task['task_id']}"


def _validate_input(operation: str, params: dict) -> None:
    allowed = {"category_id", "title", "image_url", "full_category_tree", "require_schema_metadata",
               "require_schema_hints", "require_schema_unit_rules"}
    if set(params) - allowed:
        raise ValueError("invalid task input")
    category, title = params.get("category_id"), params.get("title")
    if (not isinstance(category, str) or not re.fullmatch(r"[0-9]{1,32}", category)
            or not isinstance(title, str) or not title.strip() or len(title) > 10000):
        raise ValueError("invalid task input")
    for key in ("full_category_tree", "require_schema_metadata", "require_schema_hints", "require_schema_unit_rules"):
        if key in params and type(params[key]) is not bool:
            raise ValueError("invalid task input")
    if (operation != "tree" and params.get("full_category_tree")) or (
            operation != "schema" and any(params.get(key) for key in
                ("require_schema_metadata", "require_schema_hints", "require_schema_unit_rules"))):
        raise ValueError("invalid task input")
    if (operation == "schema" and len(title) > 500) or (operation == "search" and len(title) > 120):
        raise ValueError("invalid task input")
    if operation in {"search", "predict"} and category != "0":
        raise ValueError("invalid task input")
    image = params.get("image_url")
    if operation == "predict":
        if not isinstance(image, str) or len(image) > 10000 or any(ord(c) < 33 or ord(c) == 127 for c in image):
            raise ValueError("invalid task input")
        try:
            parsed = urlsplit(image)
            _ = parsed.port
        except ValueError:
            raise ValueError("invalid task input") from None
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("invalid task input")
    elif image is not None:
        raise ValueError("invalid task input")


def _supports(task: dict, shop: dict) -> bool:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(shop.get("capability_version", "")))
    if not match:
        return False
    version = tuple(int(value) for value in match.groups())
    params = task["params"]
    required = ((2, 0, 3) if params.get("require_schema_unit_rules") else
                (2, 0, 2) if params.get("require_schema_hints") else
                (2, 0, 1) if params.get("full_category_tree") or params.get("require_schema_metadata") else
                (2, 0, 0))
    return version >= required


class DirectTaskStore:
    def __init__(self, path: Path | None, *, clock=time.time, lease_seconds: int = 90):
        self.cache = CategoryCache(path)
        self.clock = clock
        self.lease_seconds = lease_seconds

    @contextmanager
    def _transaction(self):
        db = None
        try:
            db = self.cache._connect()
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except (sqlite3.Error, OSError, CacheUnavailable) as error:
            if db is not None:
                db.rollback()
            raise DirectTaskUnavailable() from error
        except Exception:
            if db is not None:
                db.rollback()
            raise
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def _put(db, kind: str, shop: str, key: str, value):
        db.execute("INSERT INTO category_cache(kind,shop_id,cache_key,payload) VALUES (?,?,?,?) "
                   "ON CONFLICT(kind,shop_id,cache_key) DO UPDATE SET payload=excluded.payload, updated_at=CURRENT_TIMESTAMP",
                   (kind, shop, key, _json(value)))

    @staticmethod
    def _get(db, kind: str, shop: str, key: str):
        row = db.execute("SELECT payload FROM category_cache WHERE kind=? AND shop_id=? AND cache_key=?",
                         (kind, shop, key)).fetchone()
        return json.loads(row[0]) if row is not None else None

    @staticmethod
    def _delete(db, kind: str, shop: str, key: str):
        db.execute("DELETE FROM category_cache WHERE kind=? AND shop_id=? AND cache_key=?", (kind, shop, key))

    def enqueue(self, *, product_id: str, revision: int, operation: str, params: dict,
                requested_shop: str | None = None, expires_at: float | None = None,
                requested_device: str | None = None) -> str:
        if (not isinstance(product_id, str) or not 1 <= len(product_id) <= 128
                or type(revision) is not int or revision < 1
                or operation not in {"schema", "tree", "search", "predict"}
                or not isinstance(params, dict)):
            raise ValueError("invalid precheck task")
        if requested_shop is not None:
            requested_shop = str(UUID(requested_shop))
        _safe(params)
        _validate_input(operation, params)
        definition = {"product_id": product_id, "revision": revision, "operation": operation,
                      "params": params, "requested_shop": requested_shop}
        if requested_device is not None:
            if not requested_shop:
                raise ValueError("device scope requires a shop")
            definition["requested_device"] = str(UUID(requested_device))
        if expires_at is not None:
            if (not re.fullmatch(r"lookup:[0-9a-f]{32}", product_id)
                    or type(expires_at) not in (int, float) or not math.isfinite(expires_at)):
                raise ValueError("invalid lookup deadline")
            definition["expires_at"] = expires_at
        digest = hashlib.sha256(_json(definition).encode("utf-8")).hexdigest()
        with self._transaction() as db:
            existing = self._get(db, IDENTITY, product_id, str(revision))
            if existing:
                if not hmac.compare_digest(existing["request_hash"], digest):
                    raise DirectTaskConflict("product revision has a different request")
                return existing["task_id"]
            task_id = str(uuid4())
            task = {**definition, "task_id": task_id, "attempt": 0, "created_at": self.clock()}
            queue_shop = _queue_shop(requested_shop, task.get("requested_device"))
            key = _queue_key(task)
            self._put(db, PENDING, queue_shop, key, task)
            self._put(db, INDEX, QUEUE, task_id, {"kind": PENDING, "shop": queue_shop, "key": key})
            self._put(db, IDENTITY, product_id, str(revision), {"task_id": task_id, "request_hash": digest})
            return task_id

    def _expire_lookup(self, db, task: dict, *, kind: str, shop: str, key: str, now: float):
        """Retain receipts without dispatching an interactive lookup after its deadline."""
        task["params"] = {"category_id": task["params"]["category_id"]}
        task["finished_at"] = now
        self._delete(db, kind, shop, key)
        self._put(db, DONE, QUEUE, task["task_id"], task)
        self._put(db, INDEX, QUEUE, task["task_id"], {"kind": DONE, "shop": QUEUE})

    def _requeue_expired(self, db, now: float):
        rows = db.execute("SELECT shop_id,cache_key,payload FROM category_cache WHERE kind=?", (RUNNING,)).fetchall()
        active = []
        for device, task_id, raw in rows:
            task = json.loads(raw)
            # Once a result has started committing, the worker's durable
            # outbox owns recovery.  Reassigning after a timeout can overlap a
            # slow PostgreSQL commit and execute the same task twice.  Keep
            # the assignment fenced until that exact receipt is replayed.
            if task.get("completion_digest") or task["lease_until"] > now:
                active.append(task)
                continue
            if task.get("expires_at") is not None and task["expires_at"] <= now:
                self._expire_lookup(db, task, kind=RUNNING, shop=device, key=task_id, now=now)
                continue
            for key in ("device_id", "local_shop_id", "platform_shop_id", "session_revision", "credential_hash",
                        "executor_kind", "instance_id", "generation", "lease_until", "completion_digest",
                        "completion_until", "completion_nonce"):
                task.pop(key, None)
            queue_shop = _queue_shop(task.get("requested_shop"), task.get("requested_device"))
            self._delete(db, RUNNING, device, task_id)
            key = _queue_key(task)
            self._put(db, PENDING, queue_shop, key, task)
            self._put(db, INDEX, QUEUE, task_id, {"kind": PENDING, "shop": queue_shop, "key": key})
        return active

    def claim(self, *, device_id: str, credential_hash: str, shops: list[dict],
              executor_kind: str = "worker", instance_id: str | None = None,
              generation: int | None = None, accept_default: bool = True,
              accept_named: bool = False) -> dict | None:
        device_id = str(UUID(device_id))
        if executor_kind not in {"worker", "workstation"}:
            raise ValueError("invalid executor kind")
        if executor_kind == "workstation":
            if not isinstance(instance_id, str) or type(generation) is not int or not 1 <= generation <= 9007199254740991:
                raise ValueError("invalid workstation instance")
            instance_id = str(UUID(instance_id))
        elif instance_id is not None or generation is not None or accept_named:
            raise ValueError("invalid worker instance")
        if len(credential_hash) != 64 or any(c not in "0123456789abcdef" for c in credential_hash):
            raise ValueError("invalid credential digest")
        with self._transaction() as db:
            now = self.clock()
            active = self._requeue_expired(db, now)
            device_tasks = [item for item in active if item["device_id"] == device_id]
            used_shops = {item["platform_shop_id"] for item in device_tasks}
            candidates = []
            for shop in shops:
                if (str(shop.get("device_id")) != device_id or shop.get("session_status") not in {"valid", "captured"}
                        or not shop.get("local_shop_id") or not shop.get("platform_shop_id")):
                    continue
                platform = shop["platform_shop_id"]
                own = sum(item["platform_shop_id"] == platform for item in device_tasks)
                total = sum(item["platform_shop_id"] == platform for item in active)
                if total >= MAX_SHOP_TASKS or (platform not in used_shops and len(used_shops) >= MAX_DEVICE_SHOPS):
                    continue
                candidates.append((own, total, shop))
            if not candidates:
                return None
            requested = sorted({str(shop["shop_id"]) for _, _, shop in candidates})
            choices = dict.fromkeys(["*", *requested]) if accept_default else {}
            if accept_named:
                choices.update({_queue_shop(shop, device_id): device_id for shop in requested})
            # Read the head of each authorized shop using the existing primary
            # key, then merge by queue time. A busy unscoped queue must not
            # starve explicitly selected shops (or vice versa).
            # Preserve existing Worker skips but avoid delaying a workstation on
            # the same device when only the Worker's capabilities are missing.
            skip_key = device_id if executor_kind == "worker" else f"{device_id}:{executor_kind}"
            skip_path = f'$.device_skip_until."{skip_key}"'
            rows = []
            for queue_shop in choices:
                rows.extend(db.execute(_PENDING_QUERY, (PENDING, queue_shop, now, skip_path, now,
                                                        100 if queue_shop == "*" else 10)).fetchall())
            rows.sort(key=lambda row: row[1])
            eligible = []
            for queue_shop, queue_key, raw in rows:
                scope = choices[queue_shop]
                task = json.loads(raw)
                task_id = task["task_id"]
                if task.get("expires_at") is not None and task["expires_at"] <= now:
                    self._expire_lookup(db, task, kind=PENDING, shop=queue_shop, key=queue_key, now=now)
                    continue
                avoid = set(task.get("avoid_platform_shops", []))
                blocked = {tuple(value) for value in task.get("avoid_snapshots", [])}
                unavailable = {(value[0], value[1], value[2]) for value in task.get("unavailable_until", [])
                               if value[3] > now and (value[4] if len(value) > 4 else "worker") == executor_kind}
                eligible = [entry for entry in candidates
                            if task.get("requested_device") == scope
                            and (queue_shop == "*" or _queue_shop(str(entry[2]["shop_id"]), scope) == queue_shop)
                            and entry[2]["platform_shop_id"] not in avoid
                            and _supports(task, entry[2])
                            and (device_id, entry[2]["local_shop_id"], entry[2]["platform_shop_id"]) not in unavailable
                            and (device_id, entry[2]["local_shop_id"], entry[2]["platform_shop_id"],
                                 entry[2].get("session_revision")) not in blocked]
                if eligible:
                    break
                # This device may lack a usable session while another device
                # can run the same task immediately. Defer only this device.
                skips = {key: value for key, value in task.get("device_skip_until", {}).items() if value > now}
                skips[skip_key] = now + 30
                task["device_skip_until"] = skips
                self._put(db, PENDING, queue_shop, queue_key, task)
            if not eligible:
                return None
            _, _, selected = min(eligible, key=lambda entry: (entry[0], entry[1], str(entry[2]["platform_shop_id"])))
            task.update({"attempt": task["attempt"] + 1, "device_id": device_id,
                         "local_shop_id": selected["local_shop_id"], "platform_shop_id": selected["platform_shop_id"],
                         "session_revision": selected.get("session_revision"), "credential_hash": credential_hash,
                         "executor_kind": executor_kind, "lease_until": now + self.lease_seconds})
            if executor_kind == "workstation":
                task.update({"instance_id": instance_id, "generation": generation})
            self._delete(db, PENDING, queue_shop, queue_key)
            self._put(db, RUNNING, device_id, task_id, task)
            self._put(db, INDEX, QUEUE, task_id, {"kind": RUNNING, "shop": device_id})
            return {key: value for key, value in task.items() if key != "credential_hash"}

    def has_active_assignments(self) -> bool:
        """Fence rollback until direct requests or durable result delivery finish."""
        with self._transaction() as db:
            return bool(self._requeue_expired(db, self.clock()))

    def current(self, task_id: str, *, device_id: str, credential_hash: str, attempt: int,
                allow_done: bool = False) -> dict:
        task_id, device_id = str(UUID(task_id)), str(UUID(device_id))
        with self._transaction() as db:
            index = self._get(db, INDEX, QUEUE, task_id)
            if not index or index["kind"] not in ({RUNNING, DONE} if allow_done else {RUNNING}):
                raise DirectTaskConflict("task is not assigned")
            task = self._get(db, index["kind"], index["shop"], task_id)
            if (not task or task.get("device_id") != device_id or task.get("attempt") != attempt
                    or not hmac.compare_digest(task.get("credential_hash", ""), credential_hash)
                    or (index["kind"] == RUNNING and not allow_done and task.get("lease_until", 0) <= self.clock())):
                raise DirectTaskConflict("task assignment changed")
            return {key: value for key, value in task.items() if key != "credential_hash"}

    def renew(self, task_id: str, *, device_id: str, credential_hash: str, attempt: int) -> float:
        task_id, device_id = str(UUID(task_id)), str(UUID(device_id))
        with self._transaction() as db:
            task = self._get(db, RUNNING, device_id, task_id)
            if (not task or task.get("attempt") != attempt or task.get("lease_until", 0) <= self.clock()
                    or not hmac.compare_digest(task.get("credential_hash", ""), credential_hash)):
                raise DirectTaskConflict("task assignment changed")
            task["lease_until"] = self.clock() + self.lease_seconds
            self._put(db, RUNNING, device_id, task_id, task)
            return task["lease_until"]

    def acknowledged(self, task_id: str, *, device_id: str, credential_hash: str,
                     attempt: int, digest: str) -> bool | None:
        task_id, device_id = str(UUID(task_id)), str(UUID(device_id))
        with self._transaction() as db:
            receipt = self._get(db, RECEIPT, task_id, str(attempt))
            if receipt is None:
                return None
            if (receipt["device_id"] != device_id or not hmac.compare_digest(receipt["credential_hash"], credential_hash)
                    or not hmac.compare_digest(receipt["digest"], digest)):
                raise DirectTaskConflict("result differs from accepted receipt")
            return receipt["accepted"]

    def finish(self, task_id: str, *, device_id: str, credential_hash: str, attempt: int,
               digest: str, apply_result, retry_kind: str | None = None) -> bool:
        """Fence stale attempts while the product transaction accepts the result.

        The callback must itself be idempotent: a crash after its commit but
        before this SQLite transaction commits can cause the same receipt to be
        applied again. The product queue already fences by revision and digest.
        """
        task_id, device_id = str(UUID(task_id)), str(UUID(device_id))
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("invalid result digest")
        if retry_kind not in (None, "session", "unavailable", "platform", "signer"):
            raise ValueError("invalid retry kind")
        nonce = str(uuid4())
        with self._transaction() as db:
            receipt = self._get(db, RECEIPT, task_id, str(attempt))
            if receipt:
                if (receipt["device_id"] != device_id or not hmac.compare_digest(receipt["credential_hash"], credential_hash)
                        or not hmac.compare_digest(receipt["digest"], digest)):
                    raise DirectTaskConflict("result differs from accepted receipt")
                return receipt["accepted"]
            index = self._get(db, INDEX, QUEUE, task_id)
            if not index or index["kind"] not in {RUNNING, DONE}:
                raise DirectTaskConflict("task is not assigned")
            task = self._get(db, index["kind"], index["shop"], task_id)
            if (not task or task.get("device_id") != device_id or task.get("attempt") != attempt
                    or not hmac.compare_digest(task.get("credential_hash", ""), credential_hash)):
                raise DirectTaskConflict("task assignment changed")
            if index["kind"] == DONE:
                if not hmac.compare_digest(task.get("result_digest", ""), digest):
                    raise DirectTaskConflict("result differs from accepted receipt")
                return task["accepted"]
            can_retry = task.get("expires_at") is None or task["expires_at"] > self.clock()
            if can_retry and (retry_kind in {"session", "unavailable", "signer"} or (retry_kind == "platform"
                    and not task.get("requested_shop") and len(set(task.get("avoid_platform_shops", []))) < 2)):
                if retry_kind == "platform":
                    task["avoid_platform_shops"] = sorted(set(task.get("avoid_platform_shops", [])) | {task["platform_shop_id"]})
                elif retry_kind == "session":
                    snapshots = task.setdefault("avoid_snapshots", [])
                    snapshot = [device_id, task["local_shop_id"], task["platform_shop_id"], task.get("session_revision")]
                    if snapshot not in snapshots:
                        snapshots.append(snapshot)
                elif retry_kind == "unavailable":
                    recent = [value for value in task.get("unavailable_until", []) if value[3] > self.clock()]
                    snapshot = [device_id, task["local_shop_id"], task["platform_shop_id"], self.clock() + 60]
                    if task.get("executor_kind", "worker") != "worker":
                        snapshot.append(task["executor_kind"])
                    recent.append(snapshot)
                    task["unavailable_until"] = recent
                else:
                    # Signing failed before any platform call. Retry the same
                    # task after a delay without excluding the shop/session.
                    task["not_before"] = self.clock() + 15
                self._put(db, RECEIPT, task_id, str(attempt), {"device_id": device_id,
                          "credential_hash": credential_hash, "digest": digest, "accepted": True})
                for key in ("device_id", "local_shop_id", "platform_shop_id", "session_revision", "credential_hash",
                            "executor_kind", "instance_id", "generation", "lease_until"):
                    task.pop(key, None)
                queue_shop = _queue_shop(task.get("requested_shop"), task.get("requested_device"))
                self._delete(db, RUNNING, device_id, task_id)
                key = _queue_key(task)
                self._put(db, PENDING, queue_shop, key, task)
                self._put(db, INDEX, QUEUE, task_id, {"kind": PENDING, "shop": queue_shop, "key": key})
                return True
            if task.get("completion_until", 0) > self.clock():
                raise DirectTaskUnavailable("result is being saved")
            previous_digest = task.get("completion_digest")
            if previous_digest and not hmac.compare_digest(previous_digest, digest):
                raise DirectTaskConflict("result differs from pending receipt")
            task.update({"completion_digest": digest, "completion_until": self.clock() + 90,
                         "completion_nonce": nonce})
            self._put(db, RUNNING, device_id, task_id, task)
            safe_task = {key: value for key, value in task.items() if key != "credential_hash"}
        try:
            accepted = bool(apply_result(safe_task))
        except Exception:
            with self._transaction() as db:
                current = self._get(db, RUNNING, device_id, task_id)
                if current and current.get("attempt") == attempt and current.get("completion_nonce") == nonce:
                    current["completion_until"] = 0
                    self._put(db, RUNNING, device_id, task_id, current)
            raise
        with self._transaction() as db:
            task = self._get(db, RUNNING, device_id, task_id)
            if not task or task.get("attempt") != attempt or task.get("completion_nonce") != nonce:
                raise DirectTaskConflict("task assignment changed while saving")
            # Keep only the fields needed to authenticate a duplicate receipt.
            task["params"] = {"category_id": task["params"]["category_id"]}
            for key in ("avoid_platform_shops", "avoid_snapshots", "unavailable_until", "not_before", "device_skip_until",
                        "completion_digest", "completion_until", "completion_nonce"):
                task.pop(key, None)
            task.update({"result_digest": digest, "accepted": accepted, "finished_at": self.clock()})
            self._delete(db, RUNNING, device_id, task_id)
            self._put(db, DONE, QUEUE, task_id, task)
            self._put(db, INDEX, QUEUE, task_id, {"kind": DONE, "shop": QUEUE})
            return accepted

    def prune_completed(self, *, older_than_seconds: int = 86400, limit: int = 1000) -> int:
        if older_than_seconds < 3600 or not 1 <= limit <= 1000:
            raise ValueError("invalid retention")
        cutoff = self.clock() - older_than_seconds
        with self._transaction() as db:
            rows = db.execute("SELECT cache_key,payload FROM category_cache WHERE kind=? AND shop_id=? "
                              "AND json_extract(payload,'$.finished_at')<? LIMIT ?", (DONE, QUEUE, cutoff, limit)).fetchall()
            for task_id, raw in rows:
                task = json.loads(raw)
                self._delete(db, DONE, QUEUE, task_id)
                self._delete(db, INDEX, QUEUE, task_id)
                self._delete(db, IDENTITY, task["product_id"], str(task["revision"]))
                db.execute("DELETE FROM category_cache WHERE kind=? AND shop_id=?", (RECEIPT, task_id))
            return len(rows)
