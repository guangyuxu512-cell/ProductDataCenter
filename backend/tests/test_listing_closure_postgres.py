"""Full guarded moves in an explicitly named, disposable PostgreSQL database."""
import hashlib
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.core.security.scoped_tokens import MASTER, Principal
from app.modules.listing_closure.schemas import Batch, MoveRetry, Rules
from app.modules.listing_closure.service import ClosureService
from app.modules.listing_closure.store import ClosureError, ClosureStore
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
    saved = service.save_rules(Rules(enabled=True, publishedGroupId=published, attributeFailedGroupId=repair), MASTER)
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
    service.schedule_moves()
    assert service.reconcile(str(batches[0].batchId), products[0])
    assert get_group(engine, products[0]) == published
    # Simulate a human moving a different product after the intent was saved.
    with engine.begin() as conn:
        conn.execute(text("UPDATE products SET group_id=CAST(:group AS uuid) WHERE product_id=:id"), {"id": products[1], "group": manual})
        conn.execute(text("UPDATE products SET uu_json=CAST(:package AS jsonb) WHERE product_id=:id"),
                     {"id": products[2], "package": '{"changed":true}'})
    assert not service.reconcile(str(batches[1].batchId), products[1])
    assert not service.reconcile(str(batches[2].batchId), products[2])
    assert get_group(engine, products[1]) == manual and get_group(engine, products[2]) == source
    assert service.query([products[0], products[1]], MASTER)[0]["shops"]
    assert service.query([products[0]], Principal("limited", frozenset({"product.read"}), frozenset({source}))) == []
    # Only an explicit, version-fenced operator action can resolve a conflict.
    valid_version = store.batch(str(batches[1].batchId))["products"][0]["version"]
    retried = service.retry_move(MoveRetry(batchId=batches[1].batchId, productId=products[1], groupId=manual,
                                          productVersion=valid_version), MASTER)
    assert retried["status"] == "completed" and get_group(engine, products[1]) == published
    stale_version = store.batch(str(batches[2].batchId))["products"][0]["version"]
    with pytest.raises(ClosureError):
        service.retry_move(MoveRetry(batchId=batches[2].batchId, productId=products[2], groupId=source,
                                     productVersion=stale_version), MASTER)
    # An update to the rule is a fence: pending work keeps its original intent.
    service.save_rules(Rules(version=saved.version, enabled=True, publishedGroupId=repair, attributeFailedGroupId=published), MASTER)
    assert not service.reconcile(str(batches[3].batchId), products[3])
    assert get_group(engine, products[3]) == source
    for batch in batches[2:]:
        assert store.batch(str(batch.batchId))["moves"][0]["status"] == "conflict"
    with pytest.raises(ClosureError):
        service.read(str(batches[0].batchId), Principal("limited", frozenset({"product.read"}), frozenset({source})))


def test_committed_move_is_confirmed_after_process_restart(engine, tmp_path):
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
    service.save_rules(Rules(enabled=True, publishedGroupId=destination, attributeFailedGroupId=repair), MASTER)
    batch = Batch.model_validate({"batchId": str(uuid4()), "saleType": 0, "products": [{"productId": identity,
        "groupId": source, "productVersion": version, "shopIds": ["11"]}]})
    service.register(batch, MASTER)
    row = store.batch(str(batch.batchId))["attempts"][0]
    accept(store, [event(batch, row, 1, "published", version=version)])
    service.schedule_moves()
    # PG committed, process ended before recording confirmation in SQLite.
    with engine.begin() as conn:
        conn.execute(text("UPDATE products SET group_id=CAST(:group AS uuid) WHERE product_id=:id"), {"id": identity, "group": destination})
    restarted = ClosureService(engine, ClosureStore(path), BASE)
    assert restarted.reconcile(str(batch.batchId), identity)
    assert restarted.store.batch(str(batch.batchId))["moves"][0]["status"] == "completed"
