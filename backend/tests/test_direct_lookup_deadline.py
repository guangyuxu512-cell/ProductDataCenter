"""Interactive lookup deadlines must not disrupt durable product prechecks."""
from types import SimpleNamespace
from uuid import uuid4
import json
import sqlite3
import time

import pytest

from app.modules.category_lookup import worker_lookup
from app.modules.prechecks.direct_store import DirectTaskConflict, DirectTaskStore, DONE, PENDING, QUEUE


@pytest.fixture
def memory_store():
    uri = "file:lookup-deadline-" + uuid4().hex + "?mode=memory&cache=shared"
    root = sqlite3.connect(uri, uri=True, timeout=30)
    root.execute("""CREATE TABLE category_cache(kind TEXT NOT NULL, shop_id TEXT NOT NULL,
        cache_key TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(kind, shop_id, cache_key))""")

    class MemoryCache:
        def _connect(self):
            return sqlite3.connect(uri, uri=True, timeout=30)

    now = [1000.0]
    store = DirectTaskStore(None, clock=lambda: now[0], lease_seconds=30)
    store.cache = MemoryCache()
    yield store, now, root
    root.close()


def _lookup(store, deadline):
    return store.enqueue(product_id="lookup:" + uuid4().hex, revision=1, operation="schema",
                         params={"category_id": "123", "title": "fixture"}, expires_at=deadline)


def _product(store):
    return store.enqueue(product_id="product-1", revision=1, operation="schema",
                         params={"category_id": "123", "title": "fixture"})


def _shop(device):
    return {"device_id": device, "local_shop_id": "local-fixture", "platform_shop_id": "platform-fixture",
            "shop_id": str(uuid4()), "session_status": "valid", "session_revision": "fixture",
            "capability_version": "2.0.3"}


def test_offline_target_never_falls_back_or_runs_an_expired_lookup(memory_store):
    store, now, root = memory_store
    mac, win = str(uuid4()), str(uuid4())
    shared = _shop(mac)
    scope = dict(requested_shop=shared["shop_id"], requested_device=mac)
    task = store.enqueue(product_id="lookup:" + uuid4().hex, revision=1, operation="schema",
                         params={"category_id": "123", "title": "fixture"}, expires_at=now[0] + 20, **scope)
    assert store.claim(device_id=win, credential_hash="a" * 64, shops=[dict(shared, device_id=win)]) is None
    now[0] += 21
    assert store.claim(device_id=mac, credential_hash="a" * 64, shops=[shared], accept_default=False, accept_named=True,
                       executor_kind="workstation", instance_id=str(uuid4()), generation=2) is None
    assert root.execute("SELECT count(*) FROM category_cache WHERE kind=? AND cache_key=?",
                        (DONE, task)).fetchone()[0] == 1


def test_expired_pending_lookups_never_displace_a_product(memory_store):
    store, now, root = memory_store
    expired = [_lookup(store, now[0] + 20) for _ in range(3)]
    now[0] += 3600
    product = _product(store)
    device = str(uuid4())
    claimed = store.claim(device_id=device, credential_hash="a" * 64, shops=[_shop(device)])
    assert claimed["task_id"] == product
    assert root.execute("SELECT COUNT(*) FROM category_cache WHERE kind=?", (PENDING,)).fetchone()[0] == 0
    rows = root.execute("SELECT cache_key,payload FROM category_cache WHERE kind=? AND shop_id=?", (DONE, QUEUE)).fetchall()
    assert {key for key, _ in rows} == set(expired)
    assert all(json.loads(payload)["params"] == {"category_id": "123"} for _, payload in rows)


def test_running_lookup_keeps_slot_until_lease_then_is_not_reassigned(memory_store):
    store, now, _ = memory_store
    device, credential = str(uuid4()), "a" * 64
    directory = [_shop(device)]
    for _ in range(3):
        _lookup(store, now[0] + 5)
    claimed = [store.claim(device_id=device, credential_hash=credential, shops=directory) for _ in range(3)]
    product = _product(store)
    now[0] += 6
    assert store.has_active_assignments()
    assert store.claim(device_id=device, credential_hash=credential, shops=directory) is None
    now[0] += 25
    next_task = store.claim(device_id=device, credential_hash=credential, shops=directory)
    assert next_task["task_id"] == product
    with pytest.raises(DirectTaskConflict):
        store.finish(claimed[0]["task_id"], device_id=device, credential_hash=credential,
                     attempt=claimed[0]["attempt"], digest="b" * 64, apply_result=lambda _: True)


@pytest.mark.parametrize("retry_kind", ["session", "unavailable", "platform"])
def test_expired_running_lookup_receipt_is_accepted_without_retry(memory_store, retry_kind):
    store, now, _ = memory_store
    device, credential = str(uuid4()), "a" * 64
    directory = [_shop(device)]
    task_id = _lookup(store, now[0] + 5)
    claimed = store.claim(device_id=device, credential_hash=credential, shops=directory)
    now[0] += 6
    applied = []
    args = dict(device_id=device, credential_hash=credential, attempt=claimed["attempt"],
                digest="b" * 64, retry_kind=retry_kind)
    assert store.finish(task_id, **args, apply_result=lambda item: applied.append(item) or True)
    assert store.finish(task_id, **args, apply_result=lambda _: pytest.fail("duplicate result"))
    assert len(applied) == 1
    assert store.claim(device_id=device, credential_hash=credential, shops=directory) is None


def test_receipt_from_earlier_retry_survives_lookup_expiry(memory_store):
    store, now, _ = memory_store
    device, credential = str(uuid4()), "a" * 64
    directory = [_shop(device)]
    task_id = _lookup(store, now[0] + 5)
    claimed = store.claim(device_id=device, credential_hash=credential, shops=directory)
    args = dict(device_id=device, credential_hash=credential, attempt=claimed["attempt"],
                digest="b" * 64, retry_kind="session")
    assert store.finish(task_id, **args, apply_result=lambda _: pytest.fail("unexpected application"))
    now[0] += 6
    assert store.claim(device_id=device, credential_hash=credential, shops=directory) is None
    assert store.finish(task_id, **args, apply_result=lambda _: pytest.fail("receipt not preserved"))


def test_deadline_is_only_accepted_for_valid_interactive_lookup(memory_store):
    store, _, _ = memory_store
    params = {"category_id": "123", "title": "fixture"}
    for product_id, deadline in [("product-1", 1), ("lookup:bad", 1), ("lookup:" + uuid4().hex, float("nan"))]:
        with pytest.raises(ValueError):
            store.enqueue(product_id=product_id, revision=1, operation="schema", params=params, expires_at=deadline)


@pytest.mark.parametrize("direct", [False, True])
def test_lookup_sets_deadline_only_for_direct_transport(monkeypatch, direct):
    calls = []

    class Client:
        def __init__(self, settings):
            pass

        def submit_worker_precheck(self, *args, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(task_id=uuid4())

    monkeypatch.setattr(worker_lookup, "CentralApplicationClient", Client)
    monkeypatch.setattr("app.modules.prechecks.direct_client.DirectPrecheckClient", Client)
    settings = SimpleNamespace(worker_precheck_enabled=True, direct_worker_precheck_enabled=direct,
                               sku_rule_precheck_enabled=False, category_cache_file=None)
    before = time.time()
    with pytest.raises(worker_lookup.LookupError, match="worker_timeout"):
        worker_lookup.lookup(settings, operation="schema", category_id="123", title="fixture",
                             shop_id=None, timeout=0)
    assert ("expires_at" in calls[0]) is direct
    if direct:
        assert before <= calls[0]["expires_at"] <= time.time()


def test_native_only_lookup_uses_product_queue_not_retired_worker(monkeypatch):
    calls = []
    class DirectClient:
        def __init__(self, _): pass
        def submit_worker_precheck(self, *args, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(task_id=uuid4())
    monkeypatch.setattr("app.modules.prechecks.direct_client.DirectPrecheckClient", DirectClient)
    settings = SimpleNamespace(worker_precheck_enabled=False, direct_worker_precheck_enabled=False,
                               native_workstation_precheck_enabled=True, sku_rule_precheck_enabled=False,
                               category_cache_file=None)
    with pytest.raises(worker_lookup.LookupError, match="worker_timeout"):
        worker_lookup.lookup(settings, operation="schema", category_id="123", title="fixture", shop_id=None, timeout=0)
    assert calls and "expires_at" in calls[0]


def test_timed_out_lookup_cannot_be_claimed_through_the_real_direct_client(memory_store, monkeypatch):
    from app.modules.prechecks.direct_client import DirectPrecheckClient

    store, now, _ = memory_store
    now[0] = time.time() + 1
    monkeypatch.setattr(DirectPrecheckClient, "__init__", lambda self, settings: setattr(self, "store", store))
    settings = SimpleNamespace(worker_precheck_enabled=True, direct_worker_precheck_enabled=True,
                               sku_rule_precheck_enabled=False, category_cache_file=None)
    with pytest.raises(worker_lookup.LookupError, match="worker_timeout"):
        worker_lookup.lookup(settings, operation="schema", category_id="123", title="fixture",
                             shop_id=None, timeout=0)
    device = str(uuid4())
    assert store.claim(device_id=device, credential_hash="a" * 64, shops=[_shop(device)]) is None
