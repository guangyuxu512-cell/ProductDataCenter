"""Opt-in integration against the actual Listing-tool candidate's HTTP relay."""
import hashlib
import os
import json
from pathlib import Path
import sys
from http.client import HTTPConnection
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.core.config import Settings
from app.core.security.scoped_tokens import MASTER
from app.modules.listing_closure.consumer import ClosureConsumer
from app.modules.listing_closure.schemas import Batch, Retry, Rules
from app.modules.listing_closure.service import ClosureService
from app.modules.listing_closure.store import ClosureStore

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("package_mode", [False, True], ids=["direct", "temporary-package"])
def test_real_candidate_relay_and_product_consumer_end_to_end(tmp_path, package_mode):
    candidate = os.environ.get("LISTING_CLOSURE_CANDIDATE")
    if not candidate:
        pytest.skip("需要显式指定上架工具候选仓库")
    remote_control = Path(candidate) / "remote-control"
    assert (remote_control / "test_closure.py").is_file()
    if package_mode and not (remote_control / "listing_packages.py").is_file():
        pytest.skip("上架工具候选不支持临时资料包")
    sys.path.insert(0, str(remote_control))
    from test_closure import ClosureTests
    from test_receipts import GROUP, LIBRARY, entry

    url = make_url(os.environ.get("BACKEND_DATABASE_URL", ""))
    assert url.database == "product_workbench_test" and url.host in {"127.0.0.1", "localhost", "postgres"}, "拒绝非隔离数据库"
    engine = create_engine(url)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT current_database()")).scalar_one() == "product_workbench_test"
        tables = conn.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")).scalar_one()
        if tables == 0:
            for path in sorted((Path(__file__).parent / "fixtures/collector").glob("*.sql")):
                conn.exec_driver_sql(path.read_text(encoding="utf-8"))
        else:
            assert conn.execute(text("SELECT to_regclass('public.product_groups') IS NOT NULL")).scalar_one()

    relay = ClosureTests(methodName="test_three_stores_consumer_restart_late_verification_and_only_failed_target_retry")
    relay.setUp()
    try:
        product, published, repair = f"manual:{uuid4().int}", str(uuid4()), str(uuid4())
        with engine.begin() as conn:
            for name, group in [("relay-source-" + str(uuid4()), GROUP), ("relay-published-" + str(uuid4()), published),
                                ("relay-repair-" + str(uuid4()), repair)]:
                conn.execute(text("INSERT INTO product_groups(group_id,group_name) VALUES(CAST(:id AS uuid),:name) ON CONFLICT(group_id) DO NOTHING"), {"id": group, "name": name})
            conn.execute(text("INSERT INTO products(product_id,source_platform,title,group_id,uu_json) "
                              "VALUES(:id,'jushuitan','relay fixture',CAST(:group AS uuid),'{}'::jsonb)"), {"id": product, "group": GROUP})
            package = conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one()
        version = hashlib.sha256(package.encode()).hexdigest()
        store = ClosureStore(tmp_path / "product-closure.sqlite3")
        service = ClosureService(engine, store, LIBRARY)
        service.save_rules(Rules(enabled=True, publishedGroupId=published, attributeFailedGroupId=repair), MASTER)
        batch = Batch.model_validate({"batchId": str(uuid4()), "saleType": 0, "products": [{"productId": product,
            "groupId": GROUP, "productVersion": version, "shopIds": ["11", "12", "13"]}]})
        plan = service.register(batch, MASTER)
        initial = {shop["shopId"]: shop["current"] for shop in plan["products"][0]["shops"]}
        picks = [(shop, [{"productId": product, "productVersion": version, "attemptId": initial[shop]["attemptId"]}])
                 for shop in ("11", "12", "13")]
        original_images = ["https://original.example/one.jpg", "https://original.example/two.jpg",
                           "https://original.example/three.jpg"]

        def images_for(shop):
            offset = int(shop) - 11
            return original_images[offset:] + original_images[:offset]

        def dispatch(choices, *, group):
            if package_mode:
                samples = [{"shopId": shop, "groupId": group, "productId": item["productId"],
                            "productVersion": item["productVersion"], "sourcePlatform": "jushuitan",
                            "sourceProductId": "fixture", "mainImageUrls": images_for(shop)}
                           for shop, items in choices for item in items]
                status, prepared = relay.http("POST", "/packages", relay.workers[0]["aiToken"], {
                    "batchId": str(batch.batchId), "libraryBase": LIBRARY, "packages": samples})
                assert status == 200, prepared
                by_target = {(row["shopId"], row["productId"]): row for row in prepared["packages"]}
                choices = [(shop, [{"packageId": by_target[(shop, item["productId"])]["packageId"],
                                    "attemptId": item["attemptId"],
                                    **({"retryOfAttemptId": item["retryOfAttemptId"]}
                                       if "retryOfAttemptId" in item else {})} for item in items])
                           for shop, items in choices]
            payload = relay.request(choices, batch=str(batch.batchId))
            for target in payload["targets"]:
                target["groupId"] = group
            return relay.send(payload)

        def claim():
            if not package_mode:
                return relay.claim()
            owner = relay.workers[0]
            status, result = relay.http("POST", "/worker/claim", owner["workerToken"], {
                "profileId": owner["profileId"], "parallel": True, "closureVersion": 1,
                "listingPackageVersion": 1})
            assert status == 200, result
            task = result["task"]
            item = task["payload"]["targets"][0]["products"][0]
            assert item["listingPackage"]["productId"] == product
            assert item["listingPackage"]["productVersion"] == item["productVersion"]
            assert item["listingPackage"]["mainImageUrls"] == images_for(task["payload"]["targets"][0]["shopId"])
            return task

        dispatch(picks, group=GROUP)
        tasks = {row["payload"]["targets"][0]["shopId"]: row for row in [claim(),claim(),claim()]}
        ok = entry(shop="11", product=product, base=LIBRARY, task_id=tasks["11"]["taskId"], version=version,
                   skus=[{"librarySkuId": "size-m", "specIds": ["1"], "merchantCodeDigest": hashlib.sha256(b"M").hexdigest()}])
        assert relay.push([ok])[0] == 200
        relay.observe(tasks["12"], status="failed", reason="missing_attribute", version=version, product=product)
        uncertain, _ = relay.observe(tasks["13"], status="unconfirmed", version=version, product=product)
        for shop, state in [("11", "success"), ("12", "failed"), ("13", "uncertain")]:
            assert relay.finish(tasks[shop], state, product=product)[0] == 200
        assert relay.shop()[0] == 200 and relay.verify(ok)[0] == 200

        # A local transport forwards to the actual candidate HTTP server; no
        # production network or real store is involved.
        def local_transport(request):
            connection = HTTPConnection("127.0.0.1", relay.port, timeout=15)
            try:
                connection.request(request.method, request.url.raw_path.decode(), headers={"Authorization": request.headers["Authorization"]})
                response = connection.getresponse()
                return httpx.Response(response.status, content=response.read())
            finally:
                connection.close()
        token_file = tmp_path / "relay-reader"
        token_file.write_text(relay.read, encoding="utf-8")
        settings = Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
            listing_closure_library_base_url=LIBRARY, listing_closure_reader_token_file=token_file)
        consumer = ClosureConsumer(service, settings, transport=httpx.MockTransport(local_transport))
        def drain():
            while True:
                _, more = consumer.poll_once()
                if not more:
                    break
        drain()
        # A separate empty observer has never received the PDC registration.
        # Confirm using the actual relay contract, without adopting or moving these goods.
        standalone = ClosureStore(tmp_path / "ledger-only.db")
        shadow_settings = settings.model_copy(update={"listing_ledger_enabled":True,
            "listing_ledger_start_at":1,"listing_ledger_relay_after":0,
            "listing_ledger_base_url":"https://ops.example","listing_ledger_token_file":token_file})
        seen, events = {}, []
        def shadow_transport(request):
            if request.url.host != "ops.example":
                return local_transport(request)
            if request.method == "GET":
                return httpx.Response(200, json={"items":[seen[request.url.params["taskId"]]]})
            data = json.loads(request.content)
            if request.url.path.endswith("/register"):
                key = data["attemptId"]
                seen.setdefault(key, dict(data, taskId=key, sequence=1, state="pending"))
                return httpx.Response(200,json=seen[key])
            assert request.url.path.endswith("/events")
            events.append(data)
            seen[data["taskId"]].update(data)
            return httpx.Response(200,json=seen[data["taskId"]])
        other = ClosureConsumer(ClosureService(None, standalone, LIBRARY), shadow_settings,
                                transport=httpx.MockTransport(shadow_transport))
        other.poll_once()
        for _ in range(10):
            if not other.shadow.once():
                break
        assert {v["shopId"]:v["state"] for v in seen.values()} == {"11":"completed","12":"failed","13":"review"}
        assert len(events)==3
        with standalone.transaction() as db:
            assert db.execute("SELECT count(*) FROM closure_attempts").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM closure_events WHERE applied<>0").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM closure_moves").fetchone()[0] == 0
        other.client.close()
        states = {s["shopId"]: s["current"]["outcome"] for s in service.read(str(batch.batchId), MASTER)["products"][0]["shops"]}
        assert states == {"11": "published", "12": "attribute_failed", "13": "pending"}
        service.schedule_moves()
        assert store.batch(str(batch.batchId))["moves"] == []

        found, _ = relay.observe(tasks["13"], prior=uncertain, version=version, product=product)
        assert relay.shop(shop="13", platform="103")[0] == 200
        assert relay.verify(found, platformShopId="103")[0] == 200
        drain()
        service.schedule_moves()
        assert service.reconcile(str(batch.batchId), product)
        with engine.begin() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one() == repair
            conn.execute(text("UPDATE products SET uu_json=CAST(:package AS jsonb) WHERE product_id=:id"),
                         {"id": product, "package": '{"attribute":"fixed"}'})
            package = conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one()
        updated = hashlib.sha256(package.encode()).hexdigest()
        request = Retry.model_validate({"batchId": str(batch.batchId), "productId": product, "shopId": "12",
            "previousAttemptId": initial["12"]["attemptId"], "attemptId": str(uuid4()), "groupId": repair, "productVersion": updated})
        service.retry(request, MASTER)
        dispatch([("12", [{"productId": product, "productVersion": updated,
            "attemptId": str(request.attemptId), "retryOfAttemptId": initial["12"]["attemptId"]}])], group=repair)
        task = claim()
        row = entry(shop="12", product=product, base=LIBRARY, task_id=task["taskId"], version=updated)
        row["groupId"] = repair
        assert relay.push([row])[0] == 200
        assert relay.finish(task, "success", product=product)[0] == 200
        assert relay.shop(shop="12", platform="102")[0] == 200
        assert relay.verify(row, platformShopId="102")[0] == 200
        drain()
        service.schedule_moves()
        assert service.reconcile(str(batch.batchId), product)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one() == published
        shops = {s["shopId"]: s for s in service.read(str(batch.batchId), MASTER)["products"][0]["shops"]}
        assert [len(shops[s]["history"]) for s in ("11", "12", "13")] == [1, 2, 1]
        assert all(shops[s]["current"]["outcome"] == "published" for s in shops)
        from app.modules.listing_closure.audit import audit
        before = service.identities([product], MASTER)
        assert len(before) == 3 and not any(r["skuVerified"] for r in before)
        assert relay.verify(ok, skuRows=[{"platformSkuId": "987", "merchantCode": "M"}], skuSnapshotComplete=True)[0] == 200
        assert sum(consumer.sync_identity() for _ in range(5)) == 1
        verified, = [r for r in service.identities([product], MASTER) if r["skuVerified"]]
        assert verified["shopId"] == "11" and verified["skuLinks"][0]["platformSkuId"] == "987"
        report = audit(store.path, relay.filename, "https://relay.example", LIBRARY)
        assert report["matched"], report["differences"]
        assert report["attempts"] == 4 and report["unapplied"] == 0
        assert not audit(store.path, relay.filename, "https://other.example", LIBRARY)["matched"]
        consumer.client.close()
    finally:
        relay.doCleanups()
        engine.dispose()
