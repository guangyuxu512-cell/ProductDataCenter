"""Group-independent listing receipts in an explicitly named, disposable PostgreSQL database."""
import hashlib
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.core.security.scoped_tokens import MASTER, Principal
from app.modules.listing_closure.schemas import Batch, Rules
from app.modules.listing_closure.service import ClosureService
from app.modules.listing_closure.store import ClosureStore
from test_listing_closure import BASE, accept, event

pytestmark = pytest.mark.integration
# Invoked by test_postgres.py so the repository's one disposable PostgreSQL
# fixture initializes the database once for the entire integration module.
__test__ = False


@pytest.fixture(scope="module")
def engine():
    url = make_url(os.environ.get("BACKEND_DATABASE_URL", ""))
    assert url.database in {"product_workbench_test", "product_workbench_test_direct_v1"} and url.host in {"127.0.0.1", "localhost", "postgres"}, "拒绝非隔离数据库"
    db = create_engine(url)
    with db.begin() as conn:
        assert conn.execute(text("SELECT current_database()")).scalar_one() == url.database
        assert conn.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")).scalar_one() == 0, "需要全新的隔离库"
        for path in sorted((Path(__file__).parent / "fixtures/collector").glob("*.sql")):
            conn.exec_driver_sql(path.read_text(encoding="utf-8"))
    yield db
    db.dispose()


def make_product(engine, group, identity):
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO products(product_id,source_platform,title,group_id,uu_json) "
                          "VALUES(:id,'jushuitan','fixture',CAST(:group AS uuid),'{}'::jsonb)"),
                     {"id": identity, "group": group})
        package = conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": identity}).scalar_one()
    return hashlib.sha256(package.encode()).hexdigest()


def get_group(engine, identity):
    with engine.connect() as conn:
        return conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": identity}).scalar_one()


def test_guarded_move_and_recovery_preserve_manual_or_changed_products(engine, tmp_path):
    source, published, repair, manual = (str(uuid4()) for _ in range(4))
    with engine.begin() as conn:
        for name, group in [("source-" + source, source), ("published-" + published, published),
                            ("repair-" + repair, repair), ("manual-" + manual, manual)]:
            conn.execute(text("INSERT INTO product_groups(group_id,group_name) VALUES(CAST(:id AS uuid),:name)"), {"id": group, "name": name})
    store = ClosureStore(tmp_path / "closure.db")
    service = ClosureService(engine, store, BASE)
    store.save_rules(Rules(enabled=True, publishedGroupId=published, attributeFailedGroupId=repair))
    products = [f"manual:{uuid4().int}" for _ in range(4)]
    batches = []
    for identity in products:
        version = make_product(engine, source, identity)
        batch = Batch.model_validate({"batchId": str(uuid4()), "saleType": 0, "products": [{"productId": identity,
            "groupId": source, "productVersion": version, "shopIds": ["11", "12"]}]})
        service.register(batch, MASTER)
        rows = store.batch(str(batch.batchId))["attempts"]
        accept(store, [event(batch, rows[0], 1, "published", version=version),
                       event(batch, rows[1], 2, "published", version=version)], source=str(batch.batchId))
        batches.append(batch)
    assert all(get_group(engine, product) == source for product in products)
    # A manual change after the receipts must remain authoritative.
    with engine.begin() as conn:
        conn.execute(text("UPDATE products SET group_id=CAST(:group AS uuid) WHERE product_id=:id"), {"id": products[1], "group": manual})
        conn.execute(text("UPDATE products SET uu_json=CAST(:package AS jsonb) WHERE product_id=:id"),
                     {"id": products[2], "package": '{"changed":true}'})
    assert get_group(engine, products[1]) == manual and get_group(engine, products[2]) == source
    assert len(service.query([products[0], products[1]], MASTER)) == 2
    scoped = Principal("limited", frozenset({"product.read"}), frozenset({source}))
    visible = service.query(products, scoped)
    assert {item["productId"] for item in visible} == {products[0], products[2], products[3]}
    assert all(len(item["shops"]) == 2 and all(s["outcome"] == "published" for s in item["shops"]) for item in visible)
    assert all(not store.batch(str(batch.batchId))["moves"] for batch in batches)


def test_old_move_never_restarts_after_process_restart(engine, tmp_path):
    source, destination, repair = (str(uuid4()) for _ in range(3))
    with engine.begin() as conn:
        for name, group in [("restart-source-" + source, source), ("restart-dest-" + destination, destination),
                            ("restart-repair-" + repair, repair)]:
            conn.execute(text("INSERT INTO product_groups(group_id,group_name) VALUES(CAST(:id AS uuid),:name)"), {"id": group, "name": name})
    identity = f"manual:{uuid4().int}"
    version = make_product(engine, source, identity)
    path = tmp_path / "closure.db"
    store = ClosureStore(path)
    service = ClosureService(engine, store, BASE)
    store.save_rules(Rules(enabled=True, publishedGroupId=destination, attributeFailedGroupId=repair))
    batch = Batch.model_validate({"batchId": str(uuid4()), "saleType": 0, "products": [{"productId": identity,
        "groupId": source, "productVersion": version, "shopIds": ["11"]}]})
    service.register(batch, MASTER)
    row = store.batch(str(batch.batchId))["attempts"][0]
    accept(store, [event(batch, row, 1, "published", version=version)])
    # Simulate a previous release interrupted immediately before the old move.
    with store.transaction() as db:
        db.execute("INSERT INTO closure_dirty_products VALUES(?,?)", (str(batch.batchId), identity))
        db.execute("INSERT INTO closure_moves VALUES(?,?,?,?,?,1,'published','pending',NULL,?)",
                   (str(batch.batchId), identity, source, destination, version, "2026-11-29T10:00:00Z"))
    pending = store.batch(str(batch.batchId))["moves"]
    restarted = ClosureService(engine, ClosureStore(path), BASE)
    current = restarted.query([identity], MASTER)[0]
    assert current["shops"][0]["outcome"] == "published" and current["move"] is None
    assert restarted.store.health()["pendingMoves"] == 0
    assert restarted.read(str(batch.batchId), MASTER)["products"][0]["move"]["status"] == "pending"
    assert get_group(engine, identity) == source
    assert pending and restarted.store.batch(str(batch.batchId))["moves"] == pending
