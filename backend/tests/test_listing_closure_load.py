"""Opt-in synthetic consumer load; the relay integration is tested separately."""
import os
import sqlite3
import time
from uuid import uuid4

import pytest

from app.modules.listing_closure.schemas import Batch, Rules
from app.modules.listing_closure.service import ClosureService
from app.modules.listing_closure.store import ClosureStore
from test_listing_closure import BASE, VERSION, event

pytestmark = pytest.mark.integration


def test_one_hundred_thousand_receipts_and_idle_after_history(tmp_path):
    if os.environ.get("PDC_CLOSURE_STRESS") != "1":
        pytest.skip("需要显式启用合成压力测试")
    # Shared in-memory SQLite exercises the same transactional SQL without
    # leaving a large generated database on the user's computer.
    seed = ClosureStore(tmp_path / "schema.db")
    with seed.transaction() as db:
        schema = [row[0] for row in db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END")]
    uri = f"file:pdc_closure_{uuid4().hex}?mode=memory&cache=shared"
    anchor = sqlite3.connect(uri, uri=True)
    for statement in schema:
        anchor.execute(statement)
    anchor.commit()

    class MemoryStore(ClosureStore):
        def _connect(self):
            db = sqlite3.connect(uri, uri=True, timeout=15)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            return db

    store = MemoryStore(None)
    service = ClosureService(None, store)
    store.save_rules(Rules(enabled=True, publishedGroupId=uuid4(), attributeFailedGroupId=uuid4()))
    targets = []
    for batch_number in range(25):
        products = [{"productId": f"manual:{100000000 + batch_number * 100 + index}", "groupId": str(uuid4()),
                     "productVersion": VERSION, "shopIds": [str(11 + shop) for shop in range(10)]}
                    for index in range(100)]
        batch = Batch.model_validate({"batchId": str(uuid4()), "saleType": 0, "products": products})
        with store.transaction() as db:
            store.register_locked(db, batch, None, BASE)
        targets.extend((batch,row) for row in store.batch(str(batch.batchId))["attempts"])
    assert len(targets) == 25000
    count, page = 0, []
    started = time.perf_counter()
    for revision in range(4):
        for batch, row in targets:
            count += 1
            outcome = "published" if revision == 3 else "pending"
            page.append(event(batch, row, count, outcome, revision=revision,
                              version=VERSION if revision else None, submission="submitted" if revision == 2 else "unknown"))
            if len(page) == 100:
                after = str(count - len(page))
                store.accept_page("load-reader", BASE, after, {"items": page, "nextCursor": str(count), "hasMore": True})
                service.schedule_moves()
                page = []
    assert not page and count == 100000 and store.cursor("load-reader") == "100000"
    while True:
        with store.transaction() as db:
            remaining = db.execute("SELECT COUNT(*) FROM closure_dirty_products").fetchone()[0]
        if not remaining:
            break
        service.schedule_moves()
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM closure_events WHERE applied=1").fetchone()[0] == 100000
        assert db.execute("SELECT COUNT(*) FROM closure_moves WHERE kind='published'").fetchone()[0] == 2500
        db.execute("UPDATE closure_moves SET status='completed'")
    elapsed = time.perf_counter() - started
    idle_start = time.perf_counter()
    for _ in range(100):
        service.schedule_moves()
    print(f"synthetic_receipts={count} targets={len(targets)} elapsed_seconds={elapsed:.2f} idle_100_seconds={time.perf_counter()-idle_start:.3f}")
    anchor.close()
