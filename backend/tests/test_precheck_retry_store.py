import hashlib

import pytest

from app.modules.prechecks.retry_store import PrecheckRetryStore, RetryStoreConflict, RetryStoreUnavailable


def test_receipt_is_durable_exact_and_idempotent(tmp_path):
    cache = tmp_path / 'category.sqlite3'
    store = PrecheckRetryStore(cache)
    wire = b'{ "status" : "failed", "error_code":"PLATFORM_BUSINESS_REJECTED" }'
    digest = hashlib.sha256(wire).hexdigest()
    store.put('product-1', 3, 'task-1', digest, wire, 'platform')
    store.put('product-1', 3, 'task-1', digest, wire, 'platform')
    restored = PrecheckRetryStore(cache).latest('product-1', 3)
    assert restored is not None and restored.body == wire and not restored.dispatched
    assert wire.decode() not in repr(restored)
    store.mark_dispatched(restored)
    assert store.latest('product-1', 3).dispatched
    store.record_attempt(restored)
    assert PrecheckRetryStore(cache).latest('product-1', 3).attempts == 1
    with pytest.raises(RetryStoreConflict):
        store.put('product-2', 3, 'task-1', digest, wire, 'platform')
    with pytest.raises(RetryStoreUnavailable):
        store.put('product-1', 3, 'task-2', '0' * 64, wire, 'platform')


def test_cleanup_never_removes_newer_revision(tmp_path):
    store = PrecheckRetryStore(tmp_path / 'category.sqlite3')
    wire = b'{"status":"failed"}'
    digest = hashlib.sha256(wire).hexdigest()
    for revision in (1, 2, 3):
        store.put('product-1', revision, f'task-{revision}', digest, wire, 'platform')
    store.clear_older_revisions('product-1', 2)
    assert store.latest('product-1', 1) is None
    assert store.latest('product-1', 2) is not None
    assert store.latest('product-1', 3) is not None
    store.clear_revision('product-1', 2)
    assert store.latest('product-1', 2) is None
    assert store.latest('product-1', 3) is not None


def test_unconfigured_or_oversized_receipt_fails_closed(tmp_path):
    with pytest.raises(RetryStoreUnavailable):
        PrecheckRetryStore(None).latest('product-1', 1)
    wire = b'x' * 8193
    with pytest.raises(RetryStoreUnavailable):
        PrecheckRetryStore(tmp_path / 'category.sqlite3').put(
            'product-1', 1, 'task-1', hashlib.sha256(wire).hexdigest(), wire, 'platform')


def test_offline_time_does_not_delete_a_pending_receipt(tmp_path, monkeypatch):
    store = PrecheckRetryStore(tmp_path / 'category.sqlite3')
    wire = b'{"status":"failed"}'
    digest = hashlib.sha256(wire).hexdigest()
    monkeypatch.setattr('app.modules.prechecks.retry_store.time.time', lambda: 1)
    store.put('product-1', 1, 'task-1', digest, wire, 'platform')
    monkeypatch.setattr('app.modules.prechecks.retry_store.time.time', lambda: 1_000_000)
    store.put('product-2', 1, 'task-2', digest, wire, 'platform')
    assert store.latest('product-1', 1).body == wire
