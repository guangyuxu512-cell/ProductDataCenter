from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import sqlite3
from uuid import UUID, uuid4

import pytest

from app.modules.prechecks.direct_store import (DirectTaskConflict, DirectTaskStore, IDENTITY, INDEX, PENDING,
                                                QUEUE, _PENDING_QUERY, _queue_key)
from app.modules.category_lookup.cache import CategoryCache


def shop(device, platform):
    return {"device_id": device, "local_shop_id": "local-" + platform,
            "platform_shop_id": platform, "shop_id": str(uuid4()),
            "session_status": "valid", "session_revision": "a" * 64,
            "capability_version": "2.0.3"}


def enqueue(store, number, **kwargs):
    return store.enqueue(product_id=str(number), revision=1, operation="schema",
                         params={"category_id": "123", "title": "fixture"}, **kwargs)


def executor(kind):
    return ({"executor_kind": kind, "instance_id": "22222222-2222-4222-8222-222222222222", "generation": 1}
            if kind == "workstation" else {"executor_kind": kind})


def test_targeted_workstation_and_default_device_same_shop(tmp_path):
    clock = [100.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: clock[0])
    windows, mac, other = (str(uuid4()) for _ in range(3))
    base = shop(windows, "same")
    def claim(device):
        return store.claim(device_id=device, credential_hash="a" * 64, shops=[dict(base, device_id=device)],
                           accept_default=device == windows, accept_named=device != windows, **executor("workstation"))
    normal = enqueue(store, 1)
    clock[0] += 1
    by_shop = enqueue(store, 2, requested_shop=base["shop_id"])
    assert claim(mac) is None
    request = dict(requested_shop=base["shop_id"], requested_device=mac)
    targeted = enqueue(store, 3, **request)
    assert enqueue(store, 3, **request) == targeted
    with pytest.raises(DirectTaskConflict):
        enqueue(store, 3, **dict(request, requested_device=other))
    with pytest.raises(ValueError):
        enqueue(store, 4, requested_device=mac)
    assert claim(other) is None
    assert claim(windows)["task_id"] == normal
    assert claim(windows)["task_id"] == by_shop
    assert claim(windows) is None
    first = claim(mac)
    assert first["task_id"] == targeted and first["attempt"] == 1
    # A device restart must not put a targeted request on the shared queue.
    clock[0] += store.lease_seconds + 1
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: clock[0])
    assert claim(windows)["task_id"] == normal
    assert claim(windows)["task_id"] == by_shop
    assert claim(windows) is None and claim(other) is None
    second = claim(mac)
    assert second["task_id"] == targeted and second["attempt"] == 2
    assert claim(mac) is None


def test_two_workstations_race_same_shop_never_take_each_others_jobs(tmp_path):
    store = DirectTaskStore(tmp_path / "route.sqlite3")
    windows, mac = str(uuid4()), str(uuid4())
    shared = shop(windows, "shared")
    regular = enqueue(store, 1, requested_shop=shared["shop_id"])
    directed = enqueue(store, 2, requested_shop=shared["shop_id"], requested_device=mac)
    def claim(device):
        task = store.claim(device_id=device, credential_hash="a" * 64, shops=[dict(shared, device_id=device)],
                           accept_default=device != mac, accept_named=device == mac, **executor("workstation"))
        return (device, task["task_id"]) if task else None
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(filter(None, pool.map(claim, [windows, mac] * 8)))
    assert Counter(claims) == Counter([(windows, regular), (mac, directed)])


def test_single_workstation_claims_both_queues_once_and_only_its_own_named_jobs(tmp_path):
    store = DirectTaskStore(tmp_path / "combined.sqlite3")
    mac, other = str(uuid4()), str(uuid4())
    shared = shop(mac, "shared")
    named = dict(requested_shop=shared["shop_id"])
    foreign = enqueue(store, 1, **named, requested_device=other)
    mine = enqueue(store, 2, **named, requested_device=mac)
    normal = enqueue(store, 3)
    specific = enqueue(store, 4, **named)

    def claim(device):
        task = store.claim(device_id=device, credential_hash="a" * 64, shops=[dict(shared, device_id=device)],
                           accept_named=True, **executor("workstation"))
        return task["task_id"] if task else None

    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(filter(None, pool.map(claim, [mac] * 12)))
    assert Counter(claims) == Counter([mine, normal, specific])
    # Finish the batch before checking the fourth job on this same shop.
    for task_id in claims:
        assert store.finish(task_id, device_id=mac, credential_hash="a" * 64, attempt=1,
                            digest="b" * 64, apply_result=lambda _: True)
    assert claim(other) == foreign


def test_enqueue_is_revision_idempotent_and_rejects_credentials(tmp_path):
    store = DirectTaskStore(tmp_path / "cache.sqlite3")
    first = enqueue(store, 1)
    assert enqueue(store, 1) == first
    with pytest.raises(DirectTaskConflict):
        store.enqueue(product_id="1", revision=1, operation="schema", params={"category_id": "456", "title": "fixture"})
    with pytest.raises(ValueError):
        store.enqueue(product_id="2", revision=1, operation="schema", params={"cookie": "fixture"})
    with pytest.raises(ValueError):
        store.enqueue(product_id="3", revision=1, operation="predict", params={"category_id": "0",
                      "title": "fixture", "image_url": "https://user:secret@example.test/image"})
    with pytest.raises(ValueError):
        store.enqueue(product_id="4", revision=1, operation="tree", params={"category_id": "123",
                      "title": "fixture", "require_schema_unit_rules": True})


def test_five_shops_per_device_and_three_per_shop_across_devices(tmp_path):
    store = DirectTaskStore(tmp_path / "cache.sqlite3")
    devices = [str(uuid4()), str(uuid4())]
    directory = [shop(device, str(number)) for device in devices for number in range(7)]
    for number in range(60):
        enqueue(store, number)
    claimed = []
    for device in devices:
        while task := store.claim(device_id=device, credential_hash="a" * 64, shops=directory):
            claimed.append(task)
    per_device = {device: [task for task in claimed if task["device_id"] == device] for device in devices}
    assert all(len({task["platform_shop_id"] for task in rows}) <= 5 for rows in per_device.values())
    assert all(len(rows) <= 15 for rows in per_device.values())
    assert max(Counter(task["platform_shop_id"] for task in claimed).values()) <= 3
    assert len({task["task_id"] for task in claimed}) == len(claimed)


@pytest.mark.parametrize("first,second", [("worker", "workstation"), ("workstation", "worker")])
def test_skip_is_scoped_to_executor_on_same_device(tmp_path, first, second):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    device = str(uuid4())
    entry = shop(device, "123")
    task_id = store.enqueue(product_id="1", revision=1, operation="schema", params={
        "category_id": "123", "title": "fixture", "require_schema_unit_rules": True})
    assert store.claim(device_id=device, credential_hash="a" * 64, **executor(first),
                       shops=[{**entry, "capability_version": "2.0.0"}]) is None
    claimed = store.claim(device_id=device, credential_hash="a" * 64, **executor(second), shops=[entry])
    assert claimed["task_id"] == task_id
    assert claimed["executor_kind"] == second


@pytest.mark.parametrize("first,second", [("worker", "workstation"), ("workstation", "worker")])
def test_executor_specific_unavailability_does_not_block_other_executor(tmp_path, first, second):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    device = str(uuid4())
    entry = shop(device, "123")
    task_id = enqueue(store, 1)
    original = store.claim(device_id=device, credential_hash="a" * 64, **executor(first), shops=[entry])
    receipt = dict(device_id=device, credential_hash="a" * 64, attempt=original["attempt"], digest="b" * 64)
    assert store.finish(task_id, **receipt, retry_kind="unavailable", apply_result=lambda _: False)
    resumed = store.claim(device_id=device, credential_hash="a" * 64, **executor(second), shops=[entry])
    assert resumed["task_id"] == task_id
    assert resumed["attempt"] == original["attempt"] + 1
    assert store.finish(task_id, **receipt, apply_result=lambda _: pytest.fail("receipt applied twice"))


def test_mixed_executors_share_existing_device_and_shop_limits(tmp_path):
    store = DirectTaskStore(tmp_path / "cache.sqlite3")
    device = str(uuid4())
    directory = [shop(device, str(number)) for number in range(7)]
    for number in range(30):
        enqueue(store, number)
    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [pool.submit(store.claim, device_id=device, credential_hash="a" * 64, shops=directory,
                               **executor("worker" if index % 2 else "workstation")) for index in range(30)]
        claimed = [value for future in futures if (value := future.result()) is not None]
    assert len(claimed) == 15
    assert len({item["task_id"] for item in claimed}) == 15
    assert len({item["platform_shop_id"] for item in claimed}) == 5
    assert max(Counter(item["platform_shop_id"] for item in claimed).values()) == 3


def test_unknown_executor_is_not_allowed(tmp_path):
    store = DirectTaskStore(tmp_path / "cache.sqlite3")
    with pytest.raises(ValueError):
        store.claim(device_id=str(uuid4()), credential_hash="a" * 64, shops=[], executor_kind="other")


def test_expired_claim_cannot_finish_or_renew_after_reassignment(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0], lease_seconds=30)
    first, second = str(uuid4()), str(uuid4())
    directory = [shop(first, "123"), shop(second, "456")]
    task_id = enqueue(store, 1)
    original = store.claim(device_id=first, credential_hash="a" * 64, shops=directory)
    now[0] += 31
    replacement = store.claim(device_id=second, credential_hash="b" * 64, shops=directory)
    assert original["task_id"] == replacement["task_id"] == task_id
    assert replacement["attempt"] == original["attempt"] + 1
    with pytest.raises(DirectTaskConflict):
        store.renew(task_id, device_id=first, credential_hash="a" * 64, attempt=original["attempt"])
    with pytest.raises(DirectTaskConflict):
        store.finish(task_id, device_id=first, credential_hash="a" * 64, attempt=original["attempt"],
                     digest="c" * 64, apply_result=lambda _: pytest.fail("stale result applied"))


def test_late_result_is_accepted_if_no_reassignment_occurred(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0], lease_seconds=30)
    device = str(uuid4())
    task_id = enqueue(store, 1)
    task = store.claim(device_id=device, credential_hash="a" * 64, shops=[shop(device, "123")])
    now[0] += 31
    assert store.finish(task_id, device_id=device, credential_hash="a" * 64, attempt=task["attempt"],
                        digest="b" * 64, apply_result=lambda _: True)


def test_finish_is_idempotent_and_rejects_changed_result(tmp_path):
    store = DirectTaskStore(tmp_path / "cache.sqlite3")
    device = str(uuid4())
    task_id = enqueue(store, 1)
    task = store.claim(device_id=device, credential_hash="a" * 64, shops=[shop(device, "123")])
    applied = []
    arguments = dict(device_id=device, credential_hash="a" * 64, attempt=task["attempt"], digest="b" * 64)
    assert store.finish(task_id, **arguments, apply_result=lambda item: applied.append(item) or True)
    assert store.finish(task_id, **arguments, apply_result=lambda _: pytest.fail("result applied twice"))
    assert len(applied) == 1
    with pytest.raises(DirectTaskConflict):
        store.finish(task_id, **{**arguments, "digest": "c" * 64}, apply_result=lambda _: True)


def test_completed_records_are_bounded_and_pruned_without_pending_loss(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    device = str(uuid4())
    first, waiting = enqueue(store, 1), enqueue(store, 2)
    claimed = store.claim(device_id=device, credential_hash="a" * 64, shops=[shop(device, "123")])
    store.finish(claimed["task_id"], device_id=device, credential_hash="a" * 64, attempt=claimed["attempt"],
                 digest="b" * 64, apply_result=lambda _: True)
    done = store.current(claimed["task_id"], device_id=device, credential_hash="a" * 64,
                         attempt=claimed["attempt"], allow_done=True)
    assert done["params"] == {"category_id": "123"}
    now[0] += 86401
    assert store.prune_completed() == 1
    next_task = store.claim(device_id=device, credential_hash="a" * 64, shops=[shop(device, "123")])
    assert next_task["task_id"] in {first, waiting} - {claimed["task_id"]}


def test_result_callback_can_use_same_runtime_cache(tmp_path):
    path = tmp_path / "cache.sqlite3"
    store = DirectTaskStore(path)
    device = str(uuid4())
    task_id = enqueue(store, 1)
    task = store.claim(device_id=device, credential_hash="a" * 64, shops=[shop(device, "123")])
    def apply(_):
        CategoryCache(path).put_worker_result(task_id, {"status": "success"})
        return True
    assert store.finish(task_id, device_id=device, credential_hash="a" * 64, attempt=task["attempt"],
                        digest="b" * 64, apply_result=apply)
    assert CategoryCache(path).take_worker_result(task_id) == {"status": "success"}


def test_commit_timeout_never_reassigns_and_outbox_replay_recovers(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0], lease_seconds=30)
    first, second = str(uuid4()), str(uuid4())
    directory = [shop(first, "123"), shop(second, "456")]
    task_id = enqueue(store, 1)
    claimed = store.claim(device_id=first, credential_hash="a" * 64, shops=directory)
    arguments = dict(device_id=first, credential_hash="a" * 64, attempt=claimed["attempt"], digest="b" * 64)

    def delayed(_):
        now[0] += 120
        assert store.claim(device_id=second, credential_hash="c" * 64, shops=directory) is None
        raise RuntimeError("interrupted while saving")

    with pytest.raises(RuntimeError):
        store.finish(task_id, **arguments, apply_result=delayed)
    now[0] += 120
    assert store.claim(device_id=second, credential_hash="c" * 64, shops=directory) is None
    assert store.finish(task_id, **arguments, apply_result=lambda _: True)
    assert store.finish(task_id, **arguments, apply_result=lambda _: pytest.fail("applied twice"))


def test_rollback_fence_waits_for_active_but_not_expired_unfinished_work(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0], lease_seconds=30)
    device = str(uuid4())
    task_id = enqueue(store, 1)
    task = store.claim(device_id=device, credential_hash="a" * 64, shops=[shop(device, "123")])
    assert store.has_active_assignments()
    now[0] += 31
    assert not store.has_active_assignments()
    task = store.claim(device_id=device, credential_hash="a" * 64, shops=[shop(device, "123")])
    assert store.has_active_assignments()
    assert store.finish(task_id, device_id=device, credential_hash="a" * 64, attempt=task["attempt"],
                        digest="b" * 64, apply_result=lambda _: True)
    assert not store.has_active_assignments()


def test_platform_rejection_retries_other_shops_and_replays_receipts(tmp_path):
    store = DirectTaskStore(tmp_path / "cache.sqlite3")
    device = str(uuid4())
    directory = [shop(device, str(number)) for number in range(3)]
    task_id = enqueue(store, 1)
    selected = []
    prior = None
    for index in range(3):
        task = store.claim(device_id=device, credential_hash="a" * 64, shops=directory)
        selected.append(task["platform_shop_id"])
        arguments = dict(device_id=device, credential_hash="a" * 64, attempt=task["attempt"],
                         digest=str(index) * 64, retry_kind="platform")
        applied = []
        assert store.finish(task_id, **arguments, apply_result=lambda value: applied.append(value) or True)
        assert len(applied) == (1 if index == 2 else 0)
        if prior:
            assert store.finish(task_id, **prior, apply_result=lambda _: pytest.fail("receipt replayed"))
        prior = arguments
    assert len(set(selected)) == 3


def test_expired_session_waits_for_different_or_refreshed_snapshot(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    device = str(uuid4())
    entry = shop(device, "123")
    task_id = enqueue(store, 1)
    first = store.claim(device_id=device, credential_hash="a" * 64, shops=[entry])
    assert store.finish(task_id, device_id=device, credential_hash="a" * 64, attempt=first["attempt"],
                        digest="b" * 64, retry_kind="session", apply_result=lambda _: pytest.fail("expired session finalized"))
    assert store.claim(device_id=device, credential_hash="a" * 64, shops=[entry]) is None
    now[0] += 31
    updated = {**entry, "session_revision": "b" * 64}
    resumed = store.claim(device_id=device, credential_hash="a" * 64, shops=[updated])
    assert resumed["task_id"] == task_id and resumed["attempt"] == first["attempt"] + 1


def test_expired_session_does_not_delay_another_device(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    first, second = str(uuid4()), str(uuid4())
    directory = [shop(first, "123"), shop(second, "456")]
    task_id = enqueue(store, 1)
    original = store.claim(device_id=first, credential_hash="a" * 64, shops=directory)
    assert store.finish(task_id, device_id=first, credential_hash="a" * 64, attempt=original["attempt"],
                        digest="b" * 64, retry_kind="session", apply_result=lambda _: False)
    assert store.claim(device_id=first, credential_hash="a" * 64, shops=directory) is None
    replacement = store.claim(device_id=second, credential_hash="c" * 64, shops=directory)
    assert replacement["task_id"] == task_id and replacement["platform_shop_id"] == "456"


def test_scoped_and_unscoped_tasks_follow_queue_order_using_primary_index(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    device = str(uuid4())
    entry = shop(device, "123")
    scoped = enqueue(store, 1, requested_shop=entry["shop_id"])
    now[0] += 1
    enqueue(store, 2)
    now[0] += 1
    first = store.claim(device_id=device, credential_hash="a" * 64, shops=[entry])
    assert first["task_id"] == scoped
    with store._transaction() as db:
        plan = db.execute("EXPLAIN QUERY PLAN " + _PENDING_QUERY,
                          (PENDING, "*", now[0], '$.device_skip_until."fixture"', now[0], 100)).fetchall()
    assert all("USE TEMP B-TREE" not in str(row).upper() for row in plan)


def test_temporarily_unavailable_session_can_retry_without_new_snapshot(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    device = str(uuid4())
    entry = shop(device, "123")
    task_id = enqueue(store, 1)
    first = store.claim(device_id=device, credential_hash="a" * 64, shops=[entry])
    assert store.finish(task_id, device_id=device, credential_hash="a" * 64, attempt=first["attempt"],
                        digest="b" * 64, retry_kind="unavailable", apply_result=lambda _: False)
    assert store.claim(device_id=device, credential_hash="a" * 64, shops=[entry]) is None
    now[0] += 61
    resumed = store.claim(device_id=device, credential_hash="a" * 64, shops=[entry])
    assert resumed["task_id"] == task_id


def test_signer_outage_retries_same_task_and_shop_after_delay(tmp_path):
    now = [1000.0]
    store = DirectTaskStore(tmp_path / "cache.sqlite3", clock=lambda: now[0])
    device = str(uuid4())
    entry = shop(device, "123")
    task_id = enqueue(store, 1)
    first = store.claim(device_id=device, credential_hash="a" * 64, shops=[entry])
    assert store.finish(task_id, device_id=device, credential_hash="a" * 64, attempt=first["attempt"],
                        digest="b" * 64, retry_kind="signer",
                        apply_result=lambda _: pytest.fail("temporary signing failure finalized"))
    assert store.claim(device_id=device, credential_hash="a" * 64, shops=[entry]) is None
    now[0] += 16
    resumed = store.claim(device_id=device, credential_hash="a" * 64, shops=[entry])
    assert resumed["task_id"] == task_id and resumed["platform_shop_id"] == "123"
    assert resumed["attempt"] == first["attempt"] + 1


def test_concurrent_claims_never_duplicate_a_task_or_exceed_capacity(tmp_path):
    store = DirectTaskStore(tmp_path / "cache.sqlite3")
    devices = [str(uuid4()) for _ in range(5)]
    directory = [shop(device, str(number)) for device in devices for number in range(25)]
    for number in range(150):
        enqueue(store, number)
    with ThreadPoolExecutor(max_workers=25) as pool:
        futures = [pool.submit(store.claim, device_id=devices[index % len(devices)],
                               credential_hash="a" * 64, shops=directory) for index in range(125)]
        claimed = [value for future in futures if (value := future.result()) is not None]
    assert len(claimed) == 75
    assert len({item["task_id"] for item in claimed}) == len(claimed)
    assert max(Counter(item["platform_shop_id"] for item in claimed).values()) <= 3
    for device in devices:
        assert len({item["platform_shop_id"] for item in claimed if item["device_id"] == device}) <= 5


def test_one_hundred_thousand_tasks_survive_mixed_claims_retries_and_restart(tmp_path):
    """Synthetic load plus interrupted receipts; no production data is involved."""
    now = [1000.0]
    path = tmp_path / "large-queue.sqlite3"
    store = DirectTaskStore(path, clock=lambda: now[0], lease_seconds=30)
    with store._transaction() as db:
        for batch in range(100):
            rows = []
            for offset in range(1000):
                number = batch * 1000 + offset
                task_id = str(UUID(int=number + 1))
                task = {"product_id": str(number), "revision": 1, "operation": "schema",
                        "params": {"category_id": "123", "title": "synthetic"}, "requested_shop": None,
                        "task_id": task_id, "attempt": 0, "created_at": number / 1000}
                key = _queue_key(task)
                rows.extend(((PENDING, "*", key, json.dumps(task)),
                             (INDEX, QUEUE, task_id, json.dumps({"kind": PENDING, "shop": "*", "key": key})),
                             (IDENTITY, str(number), "1", json.dumps({"task_id": task_id, "request_hash": "a" * 64}))))
            db.executemany("INSERT INTO category_cache(kind,shop_id,cache_key,payload) VALUES(?,?,?,?)", rows)
    devices = [str(uuid4()) for _ in range(10)]
    directory = [shop(device, f"{index}-{number}") for index, device in enumerate(devices) for number in range(8)]
    with ThreadPoolExecutor(max_workers=15) as pool:
        jobs = [pool.submit(store.claim, device_id=devices[index % 10], credential_hash="a" * 64, shops=directory,
                            **executor("worker" if (index // 10) % 2 else "workstation")) for index in range(150)]
        claimed = [future.result() for future in jobs]
    assert all(claimed) and len({row["task_id"] for row in claimed}) == 150
    assert max(Counter(row["platform_shop_id"] for row in claimed).values()) <= 3
    assert all(len({row["platform_shop_id"] for row in claimed if row["device_id"] == device}) <= 5
               for device in devices)
    originals = {row["task_id"]: row for row in claimed}
    applied = []
    for row in claimed[:25]:
        args = dict(device_id=row["device_id"], credential_hash="a" * 64, attempt=row["attempt"],
                    digest=hashlib.sha256(row["task_id"].encode()).hexdigest())
        assert store.finish(row["task_id"], **args, apply_result=lambda task: applied.append(task["task_id"]) or True)
        assert store.finish(row["task_id"], **args, apply_result=lambda _: pytest.fail("duplicate applied"))
        with pytest.raises(DirectTaskConflict):
            store.finish(row["task_id"], **{**args, "digest": "b" * 64}, apply_result=lambda _: True)
    assert len(applied) == len(set(applied)) == 25
    for row in claimed[25:35]:
        assert store.finish(row["task_id"], device_id=row["device_id"], credential_hash="a" * 64,
                            attempt=row["attempt"], digest="c" * 64, retry_kind="unavailable",
                            apply_result=lambda _: pytest.fail("temporary failure finalized"))
    interrupted = claimed[35]
    interrupted_args = dict(device_id=interrupted["device_id"], credential_hash="a" * 64,
                            attempt=interrupted["attempt"], digest="d" * 64)
    def network_lost(_):
        raise OSError("synthetic interrupted delivery")
    with pytest.raises(OSError):
        store.finish(interrupted["task_id"], **interrupted_args, apply_result=network_lost)
    # A new service process reopens the same store after leases expire.
    now[0] += 31
    restarted = DirectTaskStore(path, clock=lambda: now[0], lease_seconds=30)
    replacement = restarted.claim(device_id=devices[0], credential_hash="a" * 64, shops=directory,
                                  **executor("workstation"))
    assert replacement and replacement["task_id"] in originals
    previous = originals[replacement["task_id"]]
    assert replacement["attempt"] == previous["attempt"] + 1
    with pytest.raises(DirectTaskConflict):
        restarted.renew(previous["task_id"], device_id=previous["device_id"], credential_hash="a" * 64,
                        attempt=previous["attempt"])
    assert restarted.finish(interrupted["task_id"], **interrupted_args, apply_result=lambda _: True)
    assert restarted.finish(interrupted["task_id"], **interrupted_args, apply_result=lambda _: pytest.fail("replayed twice"))
    with restarted._transaction() as db:
        count = db.execute("SELECT count(*) FROM category_cache WHERE kind IN (?,?,?)", (PENDING, "direct_precheck_running_v1", "direct_precheck_done_v1")).fetchone()[0]
    assert count == 100000


def test_one_hundred_thousand_queued_tasks_fill_seventy_five_slots_in_order():
    """Use memory only; exercise the actual indexed allocation over a large queue."""
    uri = "file:precheck-load-" + uuid4().hex + "?mode=memory&cache=shared"
    root = sqlite3.connect(uri, uri=True, timeout=30)
    root.execute("""CREATE TABLE category_cache(kind TEXT NOT NULL, shop_id TEXT NOT NULL,
        cache_key TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(kind,shop_id,cache_key))""")

    class MemoryCache:
        def _connect(self): return sqlite3.connect(uri, uri=True, timeout=30)

    store = DirectTaskStore(None)
    store.cache = MemoryCache()
    try:
        with root:
            for batch in range(100):
                rows = []
                for offset in range(1000):
                    number = batch * 1000 + offset
                    task_id = str(UUID(int=number + 1))
                    task = {"product_id": str(number), "revision": 1, "operation": "schema",
                            "params": {"category_id": "123", "title": "fixture"}, "requested_shop": None,
                            "task_id": task_id, "attempt": 0, "created_at": float(number)}
                    key = _queue_key(task)
                    rows.extend(((PENDING, "*", key, json.dumps(task)),
                                 (INDEX, QUEUE, task_id, json.dumps({"kind": PENDING, "shop": "*", "key": key})),
                                 (IDENTITY, str(number), "1", json.dumps({"task_id": task_id, "request_hash": "a" * 64}))))
                root.executemany("INSERT INTO category_cache(kind,shop_id,cache_key,payload) VALUES(?,?,?,?)", rows)
        devices = [str(uuid4()) for _ in range(5)]
        directory = [shop(device, str(number)) for device in devices for number in range(25)]
        claimed = [store.claim(device_id=device, credential_hash="a" * 64, shops=directory)
                   for device in devices for _ in range(15)]
        assert all(claimed) and [int(value["product_id"]) for value in claimed] == list(range(75))
        assert len({value["task_id"] for value in claimed}) == 75
        assert max(Counter(value["platform_shop_id"] for value in claimed).values()) <= 3
        for device in devices:
            assert len({value["platform_shop_id"] for value in claimed if value["device_id"] == device}) == 5
    finally:
        root.close()
