"""仅使用名称固定的隔离测试库；绝不连接 NAS 或修改生产数据。"""
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

from app.core.config import Settings
from app.modules.products.errors import GroupNameConflict
from app.modules.products.queries import parse_product_list_options
from app.modules.products.repository import ProductRepository
from app.modules.products.service import ProductService

pytestmark = pytest.mark.integration


def test_missing_product_prices_read_from_current_skus_without_writing(engine):
    from decimal import Decimal
    from uuid import uuid4

    ids = [f"manual:{uuid4().int}" for _ in range(4)]
    with engine.begin() as conn:
        for identity in ids:
            conn.execute(text("""INSERT INTO products(product_id,source_platform,title,uu_json)
                VALUES (:id,'jushuitan','价格隔离测试','{}'::jsonb)"""), {"id": identity})
        conn.execute(text("""UPDATE products SET current_price_min=6,current_price_max=8 WHERE product_id=:id"""),
                     {"id": ids[1]})
        conn.execute(text("""UPDATE products SET current_price_min=5 WHERE product_id=:id"""), {"id": ids[3]})
        for identity, sku, amount in [(ids[0], 'a', '9.90'), (ids[0], 'b', '19.90'),
                                      (ids[0], 'invalid', '0'), (ids[1], 'other', '25'),
                                      (ids[2], 'invalid', '0'), (ids[3], 'other', '40')]:
            conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
                VALUES (:id,:sku,:sku,:price,0)"""), {"id": identity, "sku": sku, "price": amount})
    repo = ProductRepository(engine)
    try:
        with engine.connect() as conn:
            before = conn.execute(text("""SELECT p.uu_json::text,p.current_price_min,p.current_price_max,q.revision
                FROM products p JOIN product_prechecks q USING(product_id) WHERE p.product_id=:id"""), {"id": ids[0]}).one()
        def listed(identity):
            return repo.list(parse_product_list_options({"productId": identity}))["items"][0]

        first = listed(ids[0])
        assert (first["current_price_min"], first["current_price_max"]) == (Decimal("9.90"), Decimal("19.90"))
        detail = repo.detail(ids[0])["product"]
        assert not first["from_operations"] and not detail.get("from_operations")
        assert (detail["current_price_min"], detail["current_price_max"]) == (Decimal("9.90"), Decimal("19.90"))
        saved = listed(ids[1])
        assert (saved["current_price_min"], saved["current_price_max"]) == (Decimal("6"), Decimal("8"))
        assert listed(ids[2])["current_price_min"] is None
        partial = listed(ids[3])
        assert (partial["current_price_min"], partial["current_price_max"]) == (Decimal("5"), None)
        with engine.connect() as conn:
            after = conn.execute(text("""SELECT p.uu_json::text,p.current_price_min,p.current_price_max,q.revision
                FROM products p JOIN product_prechecks q USING(product_id) WHERE p.product_id=:id"""), {"id": ids[0]}).one()
        assert after == before
        with engine.begin() as conn:
            conn.execute(text("UPDATE product_skus SET current_price=25.50 WHERE product_id=:id AND sku_id='b'"),
                         {"id": ids[0]})
        assert listed(ids[0])["current_price_max"] == Decimal("25.50")
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": ids})


def test_jushuitan_collector_chinese_id_verified_target_and_queue(engine, tmp_path):
    from app.modules.category_lookup.cache import CategoryCache
    from app.modules.prechecks.runner import _worker_request
    from app.modules.products.errors import ProductSourceConflict
    from app.modules.products.schemas import ProductEdit

    settings = Settings(category_cache_file=tmp_path / "verified-tree.sqlite")
    cache = CategoryCache(settings.category_cache_file)
    category = [{"id": "1000009092", "name": "餐饮厨具"}, {"id": "1000009147", "name": "砧板/菜板"}]
    cache.put("tree", "shop", "0", [{**category[0], "isLeaf": False}])
    cache.put("tree", "shop", category[0]["id"], [{**category[1], "isLeaf": True}])
    repo = ProductRepository(engine)
    service = ProductService(repo, settings)
    source = "聚水潭资料-中文-A01"
    edit = ProductEdit(expectedVersion="0" * 64, title="隔离商品", category=category,
                       mainImages=["https://fixture.invalid/main.png"],
                       attributes=[{"id": "1687", "name": "品牌", "values": [
                           {"valueId": "596120136", "name": "无品牌"}]}])
    created = []
    try:
        product = service.create_manual("隔离商品", "b" * 32, edit, source_platform="jushuitan",
                                        source_product_id=source)["productId"]
        created.append(product)
        detail = repo.detail(product)
        assert detail["product"]["source_product_id"] == source
        assert detail["sourceCategoryId"] == category[-1]["id"]
        assert detail["targetCategory"] == category
        assert detail["targetAttributes"][0]["values"] == ["无品牌"]
        assert _worker_request(product, detail, repo)[:2] == ("schema", category[-1]["id"])
        listed = repo.list(parse_product_list_options({"sourceProductId": source, "platform": "jushuitan"}))["items"][0]
        assert listed["product_id"] == product
        assert listed["target_category_path"] == "餐饮厨具 → 砧板/菜板"
        with engine.connect() as conn:
            assert conn.execute(text("SELECT state FROM product_prechecks WHERE product_id=:id"), {"id": product}).scalar_one() == "pending"
        with pytest.raises(ProductSourceConflict):
            service.create_manual("重复商品", "b" * 32, edit, source_platform="jushuitan", source_product_id=source)
        douyin = repo.create_manual("另一来源", source_platform="douyin", source_product_id=source)
        created.append(douyin)
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": created})


def test_source_identity_create_backfill_and_concurrent_deduplication(engine):
    from concurrent.futures import ThreadPoolExecutor
    from app.modules.products.errors import ProductNotFound, ProductRequestError, ProductSourceConflict
    from app.modules.products.export import current_uu_bytes
    from app.modules.products.schemas import ProductEdit
    from app.modules.prechecks.runner import _worker_request

    repo = ProductRepository(engine)
    created = []
    source_id, historical_id, race_id = "9876543210123456789", "9876543210123456788", "9876543210123456787"
    try:
        douyin = repo.create_manual("抖音采集测试", source_product_id=source_id)
        created.append(douyin)
        assert repo.detail(douyin)["product"]["source_product_id"] == source_id
        assert repo.detail(douyin)["product"]["title_status"] == "采集完成"
        package = json.loads(current_uu_bytes(repo.export_rows([douyin])[0], 100_000)[0])
        assert package["goodsId"] == source_id
        assert repo.list(parse_product_list_options({"productId": source_id, "platform": "douyin"}))["items"][0]["product_id"] == douyin
        with pytest.raises(ProductSourceConflict):
            repo.create_manual("重复采集", source_product_id=source_id)
        with pytest.raises(ProductSourceConflict):
            repo.create_manual("已有原生商品", source_product_id="3760269504500859111")

        seed = "a" * 32
        edit = ProductEdit(expectedVersion="0" * 64, title="聚水潭测试",
                           category=[{"id": "50003449", "name": "砧板/菜板"}],
                           mainImages=["https://fixture.invalid/main.png"])
        jst = repo.create_manual("聚水潭测试", seed, edit, source_platform="jushuitan", source_product_id=source_id)
        created.append(jst)
        detail = repo.detail(jst)
        assert detail["product"]["source_platform"] == "jushuitan"
        assert detail["product"]["category_path"] == "砧板/菜板"
        assert detail["sourceCategoryId"] == "50003449" and detail["targetCategory"] == []
        assert _worker_request(jst, detail, repo)[:2] == ("predict", "0")
        listed = repo.list(parse_product_list_options({"sourceProductId": source_id, "platform": "jushuitan"}))["items"][0]
        assert listed["product_id"] == jst
        assert listed["target_category_path"] == ""
        with engine.connect() as conn:
            package = conn.execute(text("SELECT uu_json FROM products WHERE product_id=:id"), {"id": jst}).scalar_one()
        assert package["goodsInfo"]["catId1"] == "50003449"
        repo.save_edit(jst, ProductEdit(expectedVersion=repo.edit_snapshot(jst)["version"],
            category=[{"id": "1000005069", "name": "居家日用"}, {"id": "1000005072", "name": "收纳整理工具"}],
            attributes=[{"id": "12", "name": "材质", "values": [{"valueId": "13", "name": "塑料"}]}]))
        detail = repo.detail(jst)
        assert detail["sourceCategoryId"] == "50003449" and detail["product"]["category_path"] == "砧板/菜板"
        assert detail["targetCategory"][-1]["id"] == "1000005072"
        assert detail["targetAttributes"][0]["valueItems"][0]["name"] == "塑料"
        assert _worker_request(jst, detail, repo)[:2] == ("schema", "1000005072")
        snapshot = repo.edit_snapshot(jst)
        assert snapshot["sourceCategoryId"] == "50003449"
        assert snapshot["category"] == detail["targetCategory"]
        assert snapshot["attributes"] == [{"id": "12", "name": "材质", "values": [{"id": "13", "name": "塑料"}]}]
        listed = repo.list(parse_product_list_options({"sourceProductId": source_id, "platform": "jushuitan"}))["items"][0]
        assert listed["target_category_path"] == "居家日用 → 收纳整理工具"
        with engine.connect() as conn:
            saved = conn.execute(text("SELECT uu_json FROM products WHERE product_id=:id"), {"id": jst}).scalar_one()
        assert saved["goodsInfo"]["catId1"] == "50003449"
        assert saved["goodsSkuInfo"] == package["goodsSkuInfo"]

        old = repo.create_manual("历史手动商品")
        created.append(old)
        with engine.connect() as conn:
            before = conn.execute(text("""SELECT p.uu_json::text, p.group_id, q.revision, q.state
                FROM products p JOIN product_prechecks q USING(product_id) WHERE p.product_id=:id"""), {"id": old}).one()
        with pytest.raises(ProductNotFound):
            repo.update_source_identity(old, historical_id, None, allowed_groups=[])
        assert repo.update_source_identity(old, historical_id, None)["sourceProductId"] == historical_id
        assert repo.update_source_identity(old, historical_id, None)["sourceProductId"] == historical_id
        with pytest.raises(ProductSourceConflict):
            repo.update_source_identity(old, source_id, None)
        with pytest.raises(ProductSourceConflict):
            repo.update_source_identity(old, None, "jushuitan")
        with pytest.raises(ProductRequestError):
            repo.update_source_identity("3760269504500859111", historical_id, None)
        with engine.connect() as conn:
            after = conn.execute(text("""SELECT p.uu_json::text, p.group_id, q.revision, q.state
                FROM products p JOIN product_prechecks q USING(product_id) WHERE p.product_id=:id"""), {"id": old}).one()
        assert after == before
        assert json.loads(current_uu_bytes(repo.export_rows([old])[0], 100_000)[0])["goodsId"] == historical_id

        def create_one():
            try:
                return repo.create_manual("并发采集", source_product_id=race_id)
            except ProductSourceConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: create_one(), range(2)))
        created.extend(value for value in results if value)
        assert sum(value is not None for value in results) == 1
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": created})


@pytest.fixture(scope="module")
def engine():
    value = os.environ.get("BACKEND_DATABASE_URL")
    if not value:
        pytest.skip("需要显式的隔离 PostgreSQL 连接")
    url = make_url(value)
    assert url.database in {"product_workbench_test", "product_workbench_test_direct_v1",
                            "product_workbench_test_worker_failover"}, "拒绝对非隔离库执行测试"
    assert url.host in {"127.0.0.1", "localhost", "postgres"}, "拒绝访问外部数据库"
    engine = create_engine(value)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT current_database()")).scalar_one() == url.database
        assert conn.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")).scalar_one() == 0, "需要全新的隔离库"
        for path in sorted((Path(__file__).parent / "fixtures/collector").glob("*.sql")):
            conn.exec_driver_sql(path.read_text(encoding="utf-8"))
        conn.execute(text("""INSERT INTO products(product_id, source_platform, source_product_id, title,
            shop_name, category_path, current_price_min, current_price_max, captured_at, uu_json)
            VALUES ('3760269504500859111', 'douyin', '3760269504500859111', '厨房收纳盒', '测试店铺', '家居/厨房',
            19.99, 29.99, '2026-10-26T08:18:34.999999+08', '{"goodsInfo":{"productId":"3760269504500859111","catId1":"100","catId2":"200","catId3":"300","catId4":"0"}}'),
            ('pdd:3760269504500859111', 'pinduoduo', '3760269504500859111', '桌面收纳盒', '测试店铺', '家居/桌面',
            9.99, 9.99, '2026-10-26T08:18:35+08', '{"goodsInfo":{"productId":"3760269504500859111","catId3":"999"}}')"""))
        conn.execute(text("""UPDATE products SET uu_json = uu_json || CAST(:attributes AS jsonb)
            WHERE product_id=:id"""), {"id": "3760269504500859111", "attributes": json.dumps({
                "category_properties_value": {"value": {"501": [{"k": "材质", "value_name": "棉"}]}},
                "goodsDetailInfo": {"product_format": [{"format": [
                    {"property_id": "502", "name": "品牌", "message": [{"desc": "测试品牌"}]},
                ]}]},
            }, ensure_ascii=False)})
        conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
            VALUES ('3760269504500859111','main',0,'','https://fixture.invalid/main.png')"""))
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
            VALUES ('3760269504500859111','sku-1','白色',19.99,0)"""))
    yield engine
    engine.dispose()


def test_operations_sourcing_import_keeps_price_and_supplier_link(engine):
    from app.modules.products.schemas import ManualProductCreate
    from app.modules.products.repository import ProductRepository
    body = ManualProductCreate.model_validate({
        'title':'测试商品','draftSeed':'a'*32,'sourcePlatform':'douyin','sourceProductId':'1234567899999999999',
        'edit':{'expectedVersion':'0'*64,'title':'测试商品',
            'mainImages':['https://fixture.invalid/main.jpg'],
            'specStructure':{'groups':[{'name':'颜色','values':[{'id':'local-white','name':'白色',
                'url':'https://fixture.invalid/white.jpg'}]}],
                'skus':[{'specIds':['local-white'],'price':'20.00','stock':'999','enabled':True}]}},
        'sourcing':{'candidateId':'11111111-1111-1111-1111-111111111111','captureVersion':'a'*64,'draftHash':'b'*64,
            'offerUrl':'https://detail.1688.com/offer/123456789.html',
            'skus':[{'sourceSkuId':'source-sku','supplierSkuId':'supplier-sku','supplierSpec':'白色',
                     'specIds':['local-white'],'unitPrice':'8.50'}]}})
    repo = ProductRepository(engine)
    product_id = repo.create_manual(body.title, body.draftSeed, body.edit, source_platform='douyin',
                                    source_product_id=body.sourceProductId, sourcing=body.sourcing)
    try:
        detail = repo.detail(product_id)
        listed = repo.list(parse_product_list_options({"productId": product_id}))["items"][0]
        for item in (listed, detail["product"]):
            assert item["from_operations"] and not item["shop_name"]
        assert detail['sourcing']['offerUrl'] == 'https://detail.1688.com/offer/123456789.html'
        assert detail['sourcing']['skus'][0]['supplierSkuId'] == 'supplier-sku'
        assert len(detail['skus']) == 1 and str(detail['skus'][0]['current_price']) == '20.00'
        assert detail['images'] and any(image['source_url'].endswith('white.jpg') for image in detail['images'])
    finally:
        with engine.begin() as conn:
            conn.execute(text('DELETE FROM products WHERE product_id=:id'), {'id':product_id})


def test_operations_import_keeps_sku_code_without_supplier_data(engine):
    from app.modules.products.schemas import ManualProductCreate, ProductEdit
    from app.modules.products.repository import ProductRepository
    body = ManualProductCreate.model_validate({
        'title':'测试商品', 'draftSeed':'a'*32, 'sourcePlatform':'douyin', 'sourceProductId':'1234567899999999998',
        'edit':{'expectedVersion':'0'*64, 'title':'测试商品', 'mainImages':['https://fixture.invalid/main.jpg'],
            'specStructure':{'groups':[{'name':'颜色','values':[{'id':'local-white','name':'白色'}]}],
                'skus':[{'specIds':['local-white'],'price':'20.00','stock':'999','enabled':True,'merchantCode':'SY123'}]}},
        'transferRef':{'candidateId':'11111111-1111-1111-1111-111111111111', 'captureVersion':'a'*64, 'draftHash':'b'*64}})
    repo = ProductRepository(engine)
    product_id = repo.create_manual(body.title, body.draftSeed, body.edit, source_platform='douyin',
                                    source_product_id=body.sourceProductId, transfer_ref=body.transferRef)
    try:
        detail = repo.detail(product_id)
        listed = repo.list(parse_product_list_options({"productId": product_id}))["items"][0]
        for item in (listed, detail["product"]):
            assert item["from_operations"] and not item["shop_name"]
        assert detail['sourcing'] is None and detail['transferRef']['draftHash'] == 'b'*64
        snapshot = repo.edit_snapshot(product_id)
        assert snapshot['skus'][0]['merchantCode'] == 'SY123'
        service = ProductService(repo, Settings(_env_file=None))
        identities = service.sku_identities(product_id)
        assert identities['version'] == snapshot['version']
        assert identities['skus'] == [{'skuId':snapshot['skus'][0]['skuId'], 'merchantCode':'SY123'}]
        repo.save_edit(product_id, ProductEdit(expectedVersion=snapshot['version'],
            skus=[{'specIds':snapshot['skus'][0]['specIds'], 'merchantCode':'SY456'}]))
        updated = service.sku_identities(product_id)
        assert updated['version'] != identities['version']
        assert updated['skus'][0]['merchantCode'] == 'SY456'
        assert str(detail['skus'][0]['current_price']) == '20.00'
    finally:
        with engine.begin() as conn:
            conn.execute(text('DELETE FROM products WHERE product_id=:id'), {'id':product_id})


def test_ai_workflow_three_failures_and_prechecks_never_move_products(engine, tmp_path):
    from uuid import uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowError, WorkflowService
    from app.modules.ai_workflow.store import WorkflowConfig, WorkflowStore
    from app.modules.prechecks.group_rules import GroupRule, GroupRules, GroupRuleStore
    from app.modules.prechecks.queue import PrecheckQueue

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(products.save_group("AI 原分组" + label)["group"]["groupId"])
    manual = str(products.save_group("AI 待人工" + label)["group"]["groupId"])
    unexpected = str(products.save_group("预检目标" + label)["group"]["groupId"])
    product = repo.create_manual("AI 流程隔离商品", group_id=source)
    store = WorkflowStore(tmp_path / "ai-workflow.sqlite3")
    store.save_config(WorkflowConfig(enabled=True, manualGroupId=manual))
    workflow = WorkflowService(engine, store)
    try:
        with engine.connect() as conn:
            original = conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one()
        ids = [str(uuid4()) for _ in range(3)]
        for index, attempt in enumerate(ids):
            claimed = workflow.claim(product, source, attempt, MASTER)
            assert claimed["status"] == "running"
            result = workflow.finish(product, attempt, "failed", "图片处理失败", None, MASTER)
            assert result["failureCount"] == index + 1
            assert result["status"] == "pending"
        assert result["stageGroupId"] == source and result["manualGroupId"] is None
        assert result["stageGroupName"] == "AI 原分组" + label and result["failureReason"] == "图片处理失败"
        assert workflow.finish(product, ids[-1], "failed", "图片处理失败", None, MASTER)["failureCount"] == 3
        with pytest.raises(WorkflowError):
            workflow.claim(product, manual, str(uuid4()), MASTER)

        rules = GroupRuleStore(tmp_path / "rules.sqlite3")
        rules.save(GroupRules(rules=[GroupRule(source="all", passed=unexpected, incomplete=unexpected)]))
        queue = PrecheckQueue(engine)
        with engine.begin() as conn:
            claim = dict(conn.execute(text("UPDATE product_prechecks SET state='running',attempts=99 "
                "WHERE product_id=:id RETURNING product_id,revision,attempts"), {"id": product}).mappings().one())
        assert queue.complete(claim, {"status": "ready", "title": "隔离商品", "issues": []})
        with engine.connect() as conn:
            current = conn.execute(text("SELECT group_id::text,uu_json::text FROM products WHERE product_id=:id"),
                                   {"id": product}).one()
        assert current == (source, original)
        assert result["failureCount"] == 3
        assert any(event["type"] == "failed" for event in result["history"])
        with engine.connect() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one() == source
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, manual, unexpected]})


def test_ai_workflow_concurrent_claims_and_system_pause(engine, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowError, WorkflowService
    from app.modules.ai_workflow.store import WorkflowStore

    repo = ProductRepository(engine)
    product = repo.create_manual("AI 并发隔离商品")
    service = WorkflowService(engine, WorkflowStore(tmp_path / "concurrent.sqlite3"))
    attempts = [str(uuid4()), str(uuid4())]
    def claim(attempt):
        try:
            return service.claim(product, None, attempt, MASTER)
        except WorkflowError as error:
            return error.status
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, attempts))
        winner = next(item for item in results if isinstance(item, dict))
        assert results.count(409) == 1
        paused = service.finish(product, winner["attemptId"], "paused", "网络不可用", None, MASTER)
        assert paused["status"] == "paused" and paused["failureCount"] == 0
        next_attempt = str(uuid4())
        assert service.claim(product, None, next_attempt, MASTER)["status"] == "running"
        with pytest.raises(WorkflowError):
            service.finish(product, winner["attemptId"], "failed", "旧结果", None, MASTER)
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})


def test_ai_workflow_recovery_never_overwrites_an_external_move(engine, tmp_path):
    from uuid import uuid4
    from app.modules.ai_workflow.service import WorkflowService
    from app.modules.ai_workflow.store import WorkflowStore

    repo = ProductRepository(engine)
    product_service = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(product_service.save_group("恢复来源" + label)["group"]["groupId"])
    manual = str(product_service.save_group("恢复人工" + label)["group"]["groupId"])
    other = str(product_service.save_group("用户移动" + label)["group"]["groupId"])
    product = repo.create_manual("AI 恢复隔离商品", group_id=source)
    store = WorkflowStore(tmp_path / "recovery.sqlite3")
    service = WorkflowService(engine, store)
    state = {"productId": product, "stageGroupId": source, "stageGroupName": "恢复来源" + label,
             "status": "routing", "failureCount": 3, "failureReason": "保存失败",
             "lastFailureAt": "2026-01-01T00:00:00Z", "attemptId": None, "actor": "legacy-admin",
             "leaseUntil": None, "manualGroupId": None, "history": [], "updatedAt": "2026-01-01T00:00:00Z",
             "pendingMove": {"sourceGroupId": source, "targetGroupId": manual,
                             "targetGroupName": "恢复人工" + label, "kind": "manual"}}
    try:
        with store.transaction() as db:
            store.put_locked(db, dict(state))
        from app.core.security.scoped_tokens import MASTER
        assert store.review_ids() == [product]
        assert service.review_counts(MASTER)["byGroup"] == {source: 1}
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET group_id=CAST(:id AS uuid) WHERE product_id=:product"),
                         {"id": other, "product": product})
        restarted = WorkflowService(engine, WorkflowStore(store.path))
        assert restarted.review_counts(MASTER)["byGroup"] == {other: 1}
        record = restarted.query([product], MASTER)[0]
        assert record["status"] == "routing" and record["failureCount"] == 3
        resumed = restarted.resume(product, MASTER, answer="按当前分类继续")
        assert resumed["status"] == "pending" and resumed["stageGroupId"] == other
        assert resumed["history"][-1]["reason"] == "按当前分类继续"
        assert restarted.store.review_ids() == []
        with engine.connect() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one() == other
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, manual, other]})


def test_ai_workflow_api_respects_group_scope_without_listing_exclusion(engine, tmp_path):
    from unittest.mock import patch
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.core.security.access import require_api_access
    from app.core.security.scoped_tokens import Principal
    from app.main import create_application
    from app.modules.ai_workflow.service import WorkflowService
    from app.modules.ai_workflow.store import WorkflowConfig, WorkflowStore

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(products.save_group("API 来源" + label)["group"]["groupId"])
    manual = str(products.save_group("API 人工" + label)["group"]["groupId"])
    listing = str(products.save_group("API 待上架" + label)["group"]["groupId"])
    product = repo.create_manual("AI API 测试", group_id=source)
    listing_product = repo.create_manual("待上架不参与", group_id=listing)
    store = WorkflowStore(tmp_path / "api-workflow.sqlite3")
    store.save_config(WorkflowConfig(enabled=True, manualGroupId=manual))
    workflow = WorkflowService(engine, store)
    settings = Settings(_env_file=None, enable_group_writes=True, enable_product_writes=True,
                        ai_workflow_file=tmp_path / "api-workflow.sqlite3")
    principal = Principal("ai", frozenset({"product.read", "product.update"}),
                          frozenset({source, manual, listing}))
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: principal
    try:
        with patch("app.core.security.access.get_settings", return_value=settings), \
             patch("app.modules.ai_workflow.api._service", return_value=workflow), TestClient(app) as client:
            before = client.post("/api/v1/ai-workflow/query", json={"productIds": [product, listing_product]}).json()["items"]
            initial = {item["productId"]: item for item in before}
            assert initial[product]["status"] == "pending" and initial[product]["hasStageRecord"] is False
            assert initial[listing_product]["status"] == "pending" and initial[listing_product]["hasStageRecord"] is False
            claim = {"productId": product, "groupId": source, "attemptId": str(uuid4())}
            assert client.post("/api/v1/ai-workflow/claim", json=claim).status_code == 200
            failure = {**claim, "outcome": "failed", "reason": "缺少品牌"}
            assert client.post("/api/v1/ai-workflow/result", json=failure).json()["failureCount"] == 1
            assert client.post("/api/v1/ai-workflow/result", json=failure).json()["failureCount"] == 1
            excluded = {"productId": listing_product, "groupId": listing, "attemptId": str(uuid4())}
            assert client.post("/api/v1/ai-workflow/claim", json=excluded).status_code == 200
            items = client.post("/api/v1/ai-workflow/query", json={"productIds": [product, listing_product]}).json()["items"]
            by_id = {item["productId"]: item for item in items}
            assert by_id[product]["failureCount"] == 1
            assert by_id[product]["hasStageRecord"] is True
            assert by_id[listing_product]["status"] == "running"
            assert by_id[listing_product]["participation"] == "active"
        limited = Principal("limited", principal.permissions, frozenset({source}))
        with pytest.raises(Exception) as error:
            workflow.claim(listing_product, listing, str(uuid4()), limited)
        assert getattr(error.value, "status", None) == 404
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"),
                         {"ids": [product, listing_product]})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, manual, listing]})


def test_ai_workflow_completion_fences_saved_version_and_keeps_listing_separate(engine, tmp_path):
    from uuid import uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowError, WorkflowService
    from app.modules.ai_workflow.store import WorkflowConfig, WorkflowStore
    from app.modules.products.schemas import ProductEdit

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(products.save_group("AI 保存" + label)["group"]["groupId"])
    manual = str(products.save_group("AI 人工" + label)["group"]["groupId"])
    listing = str(products.save_group("AI 排除上架" + label)["group"]["groupId"])
    product = repo.create_manual("保存前的商品", group_id=source)
    store = WorkflowStore(tmp_path / "version.sqlite3")
    store.save_config(WorkflowConfig(enabled=True, manualGroupId=manual, excludedGroupIds=[listing]))
    service = WorkflowService(engine, store)
    try:
        attempt = str(uuid4())
        claimed = service.claim(product, source, attempt, MASTER)
        saved = repo.save_edit(product, ProductEdit(expectedVersion=claimed["version"], title="已保存的新标题"))
        with pytest.raises(WorkflowError) as error:
            service.finish(product, attempt, "completed", "", listing, MASTER, claimed["version"])
        assert error.value.status == 409
        done = service.finish(product, attempt, "completed", "", listing, MASTER, saved["version"])
        assert done["status"] == "completed" and done["groupMoveIgnored"] and done["failureCount"] == 0
        state = service.query([product], MASTER)[0]
        assert state["status"] == "completed" and state["participation"] == "active"
        assert state["hasStageRecord"] is True
        assert any(event["type"] == "completed" for event in state["history"])
        with engine.connect() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one() == source
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, manual, listing]})


def test_ai_workflow_unrecorded_stage_keeps_previous_history(engine, tmp_path):
    from uuid import uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowService
    from app.modules.ai_workflow.store import WorkflowConfig, WorkflowStore

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(products.save_group("来源" + label)["group"]["groupId"])
    other = str(products.save_group("下一环节" + label)["group"]["groupId"])
    manual = str(products.save_group("人工" + label)["group"]["groupId"])
    product = repo.create_manual("环节状态测试", group_id=source)
    store = WorkflowStore(tmp_path / "unrecorded-stage.sqlite3")
    store.save_config(WorkflowConfig(enabled=True, manualGroupId=manual))
    workflow = WorkflowService(engine, store)
    try:
        attempt = str(uuid4())
        workflow.claim(product, source, attempt, MASTER)
        workflow.finish(product, attempt, "failed", "测试失败", None, MASTER)
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET group_id=CAST(:group_id AS uuid) WHERE product_id=:id"),
                         {"group_id": other, "id": product})
        state = workflow.query([product], MASTER)[0]
        assert state["status"] == "pending" and state["hasStageRecord"] is True
        assert state["failureCount"] == 1 and any(event["reason"] == "测试失败" for event in state["history"])
        assert store.read([product])[product]["stageGroupId"] == source  # Query is read-only.
        next_attempt = str(uuid4())
        claimed = workflow.claim(product, other, next_attempt, MASTER)
        assert workflow.query([product], MASTER)[0]["hasStageRecord"] is True
        workflow.finish(product, next_attempt, "completed", "", source, MASTER, claimed["version"])
        advanced = workflow.query([product], MASTER)[0]
        assert advanced["status"] == "completed" and advanced["hasStageRecord"] is True
        assert advanced["failureCount"] == 0 and any(event["type"] == "completed" for event in advanced["history"])
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, other, manual]})


def test_ai_workflow_excluding_running_group_keeps_failure_without_moving(engine, tmp_path):
    from uuid import UUID, uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowError, WorkflowService
    from app.modules.ai_workflow.store import WorkflowConfig, WorkflowStore

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(products.save_group("排除来源" + label)["group"]["groupId"])
    manual = str(products.save_group("排除人工" + label)["group"]["groupId"])
    product = repo.create_manual("排除时正在处理", group_id=source)
    store = WorkflowStore(tmp_path / "exclude-running.sqlite3")
    config = store.save_config(WorkflowConfig(enabled=True, manualGroupId=manual, maxFailures=1))
    workflow = WorkflowService(engine, store)
    try:
        attempt = str(uuid4())
        workflow.claim(product, source, attempt, MASTER)
        store.save_config(config.model_copy(update={"excludedGroupIds": [UUID(source)]}))
        result = workflow.finish(product, attempt, "failed", "图片处理失败", None, MASTER)
        assert result["status"] == "pending" and result["failureCount"] == 1
        state = workflow.query([product], MASTER)[0]
        assert state["participation"] == "active" and state["failureReason"] == "图片处理失败"
        assert state["failureCount"] == 1 and state["autoRoutingEnabled"] is False
        with engine.connect() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one() == source
        assert workflow.claim(product, source, str(uuid4()), MASTER)["status"] == "running"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, manual]})


def test_ai_workflow_preserves_failure_if_manual_group_disappears(engine, tmp_path):
    from uuid import uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowService
    from app.modules.ai_workflow.store import WorkflowConfig, WorkflowStore

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    manual = str(products.save_group("丢失目标" + uuid4().hex[:8])["group"]["groupId"])
    product = repo.create_manual("保留失败记录")
    store = WorkflowStore(tmp_path / "missing-target.sqlite3")
    store.save_config(WorkflowConfig(enabled=True, manualGroupId=manual, maxFailures=1))
    workflow = WorkflowService(engine, store)
    try:
        attempt = str(uuid4())
        workflow.claim(product, None, attempt, MASTER)
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM product_groups WHERE group_id=CAST(:id AS uuid)"), {"id": manual})
        result = workflow.finish(product, attempt, "failed", "修改失败", None, MASTER)
        assert result["status"] == "pending" and result["failureCount"] == 1
        assert result["failureReason"] == "修改失败" and not result["routingError"]
        assert workflow.finish(product, attempt, "failed", "修改失败", None, MASTER)["failureCount"] == 1
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})


def test_listing_feedback_uses_real_product_version_and_group_scope_without_product_writes(engine, tmp_path):
    from datetime import datetime, timezone
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.core.security.access import require_api_access
    from app.core.security.scoped_tokens import Principal
    from app.main import create_application
    from app.modules.prechecks.listing_readiness import ListingReadinessStore
    from app.modules.products.schemas import ProductEdit

    repo = ProductRepository(engine)
    service = ProductService(repo, Settings(_env_file=None))
    group = service.save_group("上架反馈隔离测试")["group"]["groupId"]
    product = repo.create_manual("待检查商品", group_id=group)
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal(
        "test", frozenset({"product.read", "product.update"}), frozenset({str(group)}))
    store = ListingReadinessStore(tmp_path / "feedback.sqlite3")
    try:
        version = repo.edit_snapshot(product)["version"]
        with engine.connect() as conn:
            before = conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one()
        with patch("app.modules.prechecks.listing_readiness_api.get_database_engine", return_value=engine), \
             patch("app.modules.prechecks.listing_readiness_api._store", return_value=store), TestClient(app) as client:
            item = {"productId": product, "version": version, "groupId": str(group), "shopId": "101", "shopName": "测试店",
                    "stage": "check", "status": "blocked", "observedAt": datetime.now(timezone.utc).isoformat(),
                    "issues": [{"kind": "product", "code": "missing_attribute", "message": "缺少材质", "tab": "attributes", "fieldId": "20"}]}
            response = client.post("/api/v1/listing-readiness/reports", json={"reports": [item]})
            assert response.status_code == 200 and response.json()["saved"] == 1
            assert client.post("/api/v1/listing-readiness/query", json={"productIds": [product]}).json()["reports"][0]["stale"] is False
            with engine.connect() as conn:
                assert conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": product}).scalar_one() == before
            repo.save_edit(product, ProductEdit(expectedVersion=version, title="用户完善后的商品"))
            assert client.post("/api/v1/listing-readiness/query", json={"productIds": [product]}).json()["reports"][0]["stale"] is True
            assert client.post("/api/v1/listing-readiness/reports", json={"reports": [item]}).json()["stale"] == [product]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})
            conn.execute(text("DELETE FROM product_groups WHERE group_id=:id"), {"id": group})


def test_scoped_tokens_enforce_group_boundaries_across_real_database_operations(engine, tmp_path):
    """The same group boundary applies to reads, writes, export, precheck and RPA."""
    import io
    import zipfile
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.main import create_application
    from app.modules.prechecks.queue import PrecheckQueue
    from app.modules.products.api import get_service

    repo = ProductRepository(engine)
    settings = Settings(_env_file=None, api_token="integration-admin", rpa_api_token="integration-rpa",
                        scoped_token_store_file=tmp_path / "tokens.sqlite3", data_root=tmp_path,
                        enable_group_writes=True, enable_product_writes=True)
    service = ProductService(repo, settings)
    group_a = service.save_group("Token 隔离 A")["group"]["groupId"]
    group_b = service.save_group("Token 隔离 B")["group"]["groupId"]
    a = repo.create_manual("Token A 商品", group_id=group_a)
    b = repo.create_manual("Token B 商品", group_id=group_b)
    created = [a, b]
    app = create_application()
    app.dependency_overrides[get_service] = lambda: service
    admin = {"Authorization": "Bearer integration-admin"}
    try:
        (tmp_path / "scope-a.png").write_bytes(b"scope-a")
        (tmp_path / "scope-b.png").write_bytes(b"scope-b")
        with engine.begin() as conn:
            for identity, path in [(a, "scope-a.png"), (b, "scope-b.png")]:
                conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
                    VALUES (:id,'main',0,:path,'')"""), {"id": identity, "path": path})
        with patch("app.core.security.access.get_settings", return_value=settings), \
             patch("app.modules.access_tokens.api.get_settings", return_value=settings), \
             patch("app.modules.products.api.get_settings", return_value=settings), \
             patch("app.modules.prechecks.api._queue", return_value=PrecheckQueue(engine)), TestClient(app) as c:
            issue = c.post("/api/v1/tokens", headers=admin, json={"name": "隔离测试",
                "permissions": ["*"], "groupIds": [str(group_a)]})
            assert issue.status_code == 201, issue.text
            auth = {"Authorization": "Bearer " + issue.json()["token"]}
            page = c.get("/api/v1/products", headers=auth).json()
            assert [x["product_id"] for x in page["items"]] == [a] and page["total"] == 1
            assert c.get("/api/v1/products", headers=auth, params={"groupId": str(group_b)}).json()["total"] == 0
            assert c.get(f"/api/v1/products/{a}", headers=auth).status_code == 200
            assert c.get(f"/api/v1/products/{b}", headers=auth).status_code == 404
            assert c.get(f"/api/v1/products/{a}/images/main/0", headers=auth).content == b"scope-a"
            assert c.get(f"/api/v1/products/{b}/images/main/0", headers=auth).status_code == 404
            a_version = c.get(f"/api/v1/products/{a}/edit", headers=auth).json()["version"]
            assert c.get(f"/api/v1/products/{b}/edit", headers=auth).status_code == 404
            b_version = repo.edit_snapshot(b)["version"]
            assert c.patch(f"/api/v1/products/{b}", headers=auth,
                           json={"expectedVersion": b_version, "title": "不应修改"}).status_code == 404
            assert c.patch(f"/api/v1/products/{a}", headers=auth,
                           json={"expectedVersion": a_version, "title": "允许修改"}).status_code == 200
            assert repo.detail(b)["product"]["title"] == "Token B 商品"
            assert c.post("/api/v1/product-groups", headers=auth, json={"name": "越界新分组"}).status_code == 403
            assert c.patch(f"/api/v1/product-groups/{group_b}", headers=auth, json={"name": "越界"}).status_code == 403
            assert c.patch("/api/v1/products/group", headers=auth,
                           json={"productIds": [a], "groupId": str(group_b)}).status_code == 403
            assert c.patch("/api/v1/products/group", headers=auth,
                           json={"productIds": [b], "groupId": str(group_a)}).json()["updated"] == []
            assert str(repo.detail(b)["product"]["group_id"]) == str(group_b)
            queue = c.post("/api/v1/prechecks/run", headers=auth, json={"productIds": [a, b]})
            assert queue.status_code == 200 and [x["productId"] for x in queue.json()["items"]] == [a]
            result = c.post("/api/v1/prechecks/query", headers=auth, json={"productIds": [a, b]})
            assert result.status_code == 200 and [x["productId"] for x in result.json()["items"]] == [a]
            exported = c.post("/api/v1/products/export-uu", headers=auth, json={"productIds": [a, b]})
            assert exported.status_code == 200
            with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
                manifest = json.loads(archive.read("manifest.json"))
            assert [x["productId"] for x in manifest["products"]] == [a]
            assert [x["groupId"] for x in c.get("/rpa/v1/product-groups", headers=auth).json()["groups"]] == [str(group_a)]
            assert c.get(f"/rpa/v1/product-groups/{group_b}/products", headers=auth).status_code == 403
            assert c.get(f"/rpa/v1/products/{a}/uu", headers=auth).status_code == 200
            assert c.get(f"/rpa/v1/products/{b}/uu", headers=auth).status_code == 404
            assert c.post("/api/v1/category-lookup/predict", headers=auth,
                          json={"productId": b}).status_code == 404
            assert [row["product_id"] for row in repo.category_paths([a, b], allowed_groups={str(group_a)})] == [a]
            source_id = "9876543210987654321"
            assert c.patch(f"/api/v1/products/{b}/source-identity", headers=auth,
                           json={"sourceProductId": source_id}).status_code == 404
            updated = c.patch(f"/api/v1/products/{a}/source-identity", headers=auth,
                              json={"sourceProductId": source_id})
            assert updated.status_code == 200 and updated.json()["sourceProductId"] == source_id
            assert c.get("/api/v1/products", headers=auth,
                         params={"sourceProductId": source_id, "platform": "douyin"}).json()["items"][0]["product_id"] == a
            assert c.post("/api/v1/products", headers=auth, json={"title": "重复采集",
                          "sourceProductId": source_id, "groupId": str(group_a)}).status_code == 409
            created_response = c.post("/api/v1/products", headers=auth,
                                      json={"title": "限定分组新建", "groupId": str(group_a), "sourcePlatform": "jushuitan",
                                            "sourceShopName": "  青山百货旗舰店  "})
            assert created_response.status_code == 200, created_response.text
            created.append(created_response.json()["productId"])
            created_detail = c.get(f"/api/v1/products/{created[-1]}", headers=auth).json()["product"]
            assert created_detail["source_platform"] == "jushuitan"
            assert created_detail["shop_name"] == "青山百货旗舰店"
            items = c.get("/api/v1/products", headers=auth, params={"sourceProductId": "", "q": "青山百货"}).json()["items"]
            assert any(item["product_id"] == created[-1] and item["shop_name"] == "青山百货旗舰店" for item in items)
            assert c.post("/api/v1/products", headers=auth,
                          json={"title": "不允许新建", "groupId": str(group_b)}).status_code == 403
            deleted = c.post("/api/v1/products/delete", headers=auth, json={"productIds": [a, b]})
            assert deleted.status_code == 200 and deleted.json()["deleted"] == [a]
            assert repo.detail(b) is not None
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": created})
            conn.execute(text("DELETE FROM product_groups WHERE group_id IN (:a,:b)"), {"a": group_a, "b": group_b})


def test_exact_id_and_second_precision(engine):
    repo = ProductRepository(engine)
    found = repo.list(parse_product_list_options({"productId": "3760269504500859111"}))
    assert found["total"] == 2
    assert found["items"][1]["main_image_url"] == "https://fixture.invalid/main.png"
    found = repo.list(parse_product_list_options({"capturedFromTime": "2026-10-26T08:18:34", "capturedToTime": "2026-10-26T08:18:34"}))
    assert found["total"] == 1 and found["items"][0]["product_id"] == "3760269504500859111"
    assert repo.list(parse_product_list_options({"q": "厨房收纳"}))["total"] == 1
    assert repo.list(parse_product_list_options({"includeTotal": "false"}))["total"] is None
    detail = repo.detail("3760269504500859111")
    assert detail["product"]["source_platform"] == "douyin" and len(detail["skus"]) == 1
    assert detail["sourceCategoryId"] == "300"
    assert detail["sourceAttributes"] == [
        {"id": "501", "name": "材质", "values": ["棉"], "valueItems": [{"valueId": "0", "name": "棉"}]},
        {"id": "502", "name": "品牌", "values": ["测试品牌"], "valueItems": [{"valueId": "0", "name": "测试品牌"}]},
    ]
    pdd_detail = repo.detail("pdd:3760269504500859111")
    assert pdd_detail["sourceCategoryId"] is None and pdd_detail["sourceAttributes"] == []
    assert "uu_json" not in detail["product"]


def test_category_paths_read_exact_package_fields_without_modifying_products(engine):
    repo = ProductRepository(engine)
    ids = ["3760269504500859111", "pdd:3760269504500859111"]
    with engine.connect() as conn:
        before = conn.execute(text("SELECT product_id, uu_json::text FROM products WHERE product_id=ANY(CAST(:ids AS text[])) ORDER BY product_id"),
                              {"ids": ids}).all()
    rows = repo.category_paths(ids)
    assert [rows[0][key] for key in ("cat1", "cat2", "cat3", "cat4")] == ["100", "200", "300", "0"]
    assert rows[1]["source_platform"] == "pinduoduo" and rows[1]["cat3"] == "999"
    with engine.connect() as conn:
        after = conn.execute(text("SELECT product_id, uu_json::text FROM products WHERE product_id=ANY(CAST(:ids AS text[])) ORDER BY product_id"),
                             {"ids": ids}).all()
    assert before == after


def test_pdd_category_display_does_not_change_saved_ids(engine):
    product_id = "pdd:3760269504500859111"
    with engine.begin() as conn:
        original = conn.execute(text("SELECT category_path FROM products WHERE product_id=:id"), {"id": product_id}).scalar_one()
        conn.execute(text("UPDATE products SET category_path=:path WHERE product_id=:id"),
                     {"id": product_id, "path": "9323 → 9481 → 10417 → 11366"})
    try:
        repo = ProductRepository(engine)
        expected = "五金工具 → 手动工具 → 扳手 → 梅花扳手"
        assert repo.detail(product_id)["product"]["category_path"] == expected
        row = next(item for item in repo.list(parse_product_list_options({"productId": product_id}))["items"]
                   if item["product_id"] == product_id)
        assert row["category_path"] == expected
        with engine.connect() as conn:
            assert conn.execute(text("SELECT category_path FROM products WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == "9323 → 9481 → 10417 → 11366"
    finally:
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET category_path=:path WHERE product_id=:id"),
                         {"id": product_id, "path": original})


def test_manual_product_can_be_edited_and_read_by_rpa(engine, tmp_path):
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.schemas import ProductEdit

    repo = ProductRepository(engine)
    product_id = repo.create_manual("手动新建商品")
    try:
        snapshot = repo.edit_snapshot(product_id)
        spec_id = snapshot["specGroups"][0]["values"][0]["id"]
        repo.save_edit(product_id, ProductEdit(expectedVersion=snapshot["version"],
            category=[{"id": "100", "name": "家居"}], mainImages=["https://fixture.invalid/main.png"],
            skus=[{"specIds": [spec_id], "price": "9.90", "stock": 5, "enabled": True}]))
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_settings] = lambda: settings
        app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            response = client.get(f"/rpa/v1/products/{product_id}/uu", headers={"Authorization": "Bearer rpa-test"})
        assert response.status_code == 200
        package = response.json()
        assert package["goodsInfo"]["goodsName"] == "手动新建商品"
        assert package["goodsInfo"]["catId1"] == "100"
        assert package["goodsSkuInfo"]["spec_detail"]["value"][0]["stock_info"]["stock_num"] == 5
        assert repo.detail(product_id)["product"]["title_status"].startswith("手动创建")
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_video_filter_on_intake_legacy_read_and_edit(engine):
    from app.modules.products.errors import ProductRequestError
    from app.modules.products.schemas import ProductEdit

    repo = ProductRepository(engine)
    video = "https://v3-dy-o.zjcdn.com/v?mime_type=video_mp4"
    photos = ["https://example.invalid/a", "https://example.invalid/b.jpg"]
    edit = ProductEdit(expectedVersion="0" * 64, mainImages=[video, *photos], detailImages=[photos[1]])
    pid = repo.create_manual("主图过滤", edit=edit)
    try:
        def main():
            return json.loads(repo.export_rows([pid])[0]["uu_text"])["goodsInfo"]["goodsImageList"]

        def check_reads(expected):
            item = repo.list(parse_product_list_options({"productId": pid}))["items"][0]
            detail = repo.detail(pid)
            for product in (item, detail["product"]):
                assert product["main_image_url"] == expected[0] and product["main_image_count"] == 2
            assert [i["source_url"] for i in detail["images"] if i["image_type"] == "main"] == expected
            assert [i["source_url"] for i in detail["images"] if i["image_type"] == "detail"] == [photos[1]]

        assert main() == photos
        check_reads(photos)
        with engine.begin() as conn:
            conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
                VALUES (:id,'main',2,'',:url)"""), {"id": pid, "url": photos[0]})
            conn.execute(text("""UPDATE product_images SET source_url=:url
                WHERE product_id=:id AND image_type='main' AND sort_order=0"""), {"id": pid, "url": video})
            conn.execute(text("""UPDATE products SET main_image_count=3,
                uu_json=jsonb_set(uu_json,'{goodsInfo,goodsImageList}',CAST(:images AS jsonb))
                WHERE product_id=:id"""), {"id": pid, "images": json.dumps([video, *reversed(photos)])})
        check_reads(photos[::-1])
        version = repo.edit_snapshot(pid)["version"]
        with pytest.raises(ProductRequestError, match="全部是视频"):
            repo.save_edit(pid, ProductEdit(expectedVersion=version, mainImages=[video]))
        assert main() == [video, *reversed(photos)]
        repo.save_edit(pid, ProductEdit(expectedVersion=version, mainImages=[photos[0], video, photos[1]]))
        assert main() == photos
        check_reads(photos)
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": pid})


def _workflow_reporting_events(store):
    db = store._open(False)
    try:
        return [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM workflow_reporting_outbox ORDER BY sequence")]
    finally:
        db.close()


def test_workflow_reporting_records_results_without_move_events(engine, tmp_path):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowService
    from app.modules.ai_workflow.store import WorkflowConfig, WorkflowStore

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(products.save_group("上报来源" + label)["group"]["groupId"])
    target = str(products.save_group("上报目标" + label)["group"]["groupId"])
    manual = str(products.save_group("上报人工" + label)["group"]["groupId"])
    product = repo.create_manual("上报隔离商品", group_id=source)
    ungrouped = repo.create_manual("上报未分组")
    store = WorkflowStore(tmp_path / "workflow-report.sqlite3", reporting_enabled=True)
    store.save_config(WorkflowConfig(enabled=True, maxFailures=3, manualGroupId=manual))
    service = WorkflowService(engine, store)
    try:
        attempt = str(uuid4())
        claim = service.claim(product, source, attempt, MASTER)
        # Change the stored lease to a still-valid earlier value so heartbeat
        # makes an observable, persisted extension in this isolated test.
        with store.transaction() as db:
            state = store.get_locked(db, product)
            state["leaseUntil"] = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(timespec="seconds")
            store.put_locked(db, state)
        service.heartbeat(product, attempt, MASTER)
        service.finish(product, attempt, "completed", "", target, MASTER, claim["version"])
        service.finish(product, attempt, "completed", "", target, MASTER, claim["version"])
        records = _workflow_reporting_events(store)
        assert [row["eventType"] for row in records] == ["work.status", "work.status", "item.result", "work.status"]
        work = [row for row in records if row["eventType"] == "work.status"]
        assert [row["detail"]["stateSequence"] for row in work] == [1, 2, 3]
        assert [row["status"] for row in work] == ["working", "working", "completed"]
        assert all(row["actor"] is None and row["attemptId"] == attempt for row in records)
        assert len({row["taskId"] for row in records}) == 1
        assert records[2]["detail"]["routingState"] == "none"
        assert records[2]["detail"]["targetGroupId"] is None
        assert not any(row["eventType"] == "item.routing" for row in records)
        assert all(row["group"]["id"] == source for row in records)

        other_attempt = str(uuid4())
        service.claim(ungrouped, None, other_attempt, MASTER)
        service.finish(ungrouped, other_attempt, "paused", "设备暂不可用", None, MASTER)
        ungrouped_rows = [row for row in _workflow_reporting_events(store) if row["subject"]["id"] == ungrouped]
        assert len(ungrouped_rows) == 3 and all(row["group"] is None for row in ungrouped_rows)
        assert store.read([ungrouped])[ungrouped]["failureCount"] == 0

        for _ in range(3):
            failure_attempt = str(uuid4())
            service.claim(ungrouped, None, failure_attempt, MASTER)
            service.finish(ungrouped, failure_attempt, "failed", "测试失败", None, MASTER)
        assert store.read([ungrouped])[ungrouped]["failureCount"] == 3
        assert all(r["eventType"] != "item.routing" for r in _workflow_reporting_events(store))
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"),
                         {"ids": [product, ungrouped]})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, target, manual]})


def test_workflow_reporting_cross_store_crashes_and_conflict(engine, tmp_path, monkeypatch):
    from uuid import uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowService
    from app.modules.ai_workflow.store import WorkflowStore

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(products.save_group("断点来源" + label)["group"]["groupId"])
    target = str(products.save_group("断点目标" + label)["group"]["groupId"])
    other = str(products.save_group("断点外部" + label)["group"]["groupId"])
    ids = [repo.create_manual("断点隔离商品", group_id=source) for _ in range(3)]
    store = WorkflowStore(tmp_path / "cross-store.sqlite3", reporting_enabled=True)
    service = WorkflowService(engine, store)
    try:
        # SQLite result/outbox commit succeeds; PostgreSQL commit fails.
        attempt = str(uuid4())
        claim = service.claim(ids[0], source, attempt, MASTER)
        def fail_commit(conn):
            raise RuntimeError("injected PostgreSQL commit failure")
        event.listen(engine, "commit", fail_commit)
        try:
            with pytest.raises(RuntimeError, match="injected"):
                service.finish(ids[0], attempt, "completed", "", target, MASTER, claim["version"])
        finally:
            event.remove(engine, "commit", fail_commit)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": ids[0]}).scalar_one() == source
        assert store.read([ids[0]])[ids[0]]["status"] == "completed"
        assert len([r for r in _workflow_reporting_events(store) if r["eventType"] == "item.result"]) == 1
        assert not any(r["eventType"] == "item.routing" for r in _workflow_reporting_events(store))
        # Replay after a lost reply never appends an event or replays the old destination.
        service.finish(ids[0], attempt, "completed", "", target, MASTER, claim["version"])
        assert len(_workflow_reporting_events(store)) == 3

        attempt2 = str(uuid4())
        claim2 = service.claim(ids[1], source, attempt2, MASTER)
        service.finish(ids[1], attempt2, "completed", "", target, MASTER, claim2["version"])
        restarted = WorkflowService(engine, WorkflowStore(store.path, reporting_enabled=True))
        restarted.finish(ids[1], attempt2, "completed", "", target, MASTER, claim2["version"])
        with engine.connect() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": ids[1]}).scalar_one() == source
        rows2 = [r for r in _workflow_reporting_events(store) if r["subject"]["id"] == ids[1]]
        assert sum(r["eventType"] == "item.result" for r in rows2) == 1
        assert not any(r["eventType"] == "item.routing" for r in rows2)

        # Before the SQLite result commit, a failure rolls back both stores.
        attempt3 = str(uuid4())
        claim3 = service.claim(ids[2], source, attempt3, MASTER)
        original_enqueue = store.enqueue_locked
        def fail_enqueue(db, payload, **kwargs):
            if payload["eventType"] == "item.result":
                raise RuntimeError("injected SQLite event failure")
            return original_enqueue(db, payload, **kwargs)
        monkeypatch.setattr(store, "enqueue_locked", fail_enqueue)
        with pytest.raises(RuntimeError, match="SQLite event"):
            service.finish(ids[2], attempt3, "completed", "", target, MASTER, claim3["version"])
        monkeypatch.setattr(store, "enqueue_locked", original_enqueue)
        assert store.read([ids[2]])[ids[2]]["status"] == "running"
        with engine.connect() as conn:
            assert conn.execute(text("SELECT group_id::text FROM products WHERE product_id=:id"), {"id": ids[2]}).scalar_one() == source

        # Manual reclassification during the outage does not discard the original attempt.
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET group_id=CAST(:group AS uuid) WHERE product_id=:id"),
                         {"group": other, "id": ids[2]})
        done = service.finish(ids[2], attempt3, "completed", "", target, MASTER, claim3["version"])
        assert done["stageGroupId"] == other and done["groupMoveIgnored"]
        rows3 = [r for r in _workflow_reporting_events(store) if r["subject"]["id"] == ids[2]]
        assert sum(r["eventType"] == "item.result" for r in rows3) == 1
        assert not any(r["eventType"] == "item.routing" for r in rows3)
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": ids})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, target, other]})


def test_workflow_reporting_old_attempts_and_expired_lease(engine, tmp_path):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from app.core.security.scoped_tokens import MASTER
    from app.modules.ai_workflow.service import WorkflowService
    from app.modules.ai_workflow.store import WorkflowStore

    repo = ProductRepository(engine)
    product = repo.create_manual("旧记录隔离商品")
    path = tmp_path / "old-workflow.sqlite3"
    old = WorkflowService(engine, WorkflowStore(path))
    attempt = str(uuid4())
    try:
        old.claim(product, None, attempt, MASTER)
        store = WorkflowStore(path, reporting_enabled=True)
        service = WorkflowService(engine, store)
        with store.transaction() as db:
            state = store.get_locked(db, product)
            state["leaseUntil"] = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(timespec="seconds")
            store.put_locked(db, state)
        service.heartbeat(product, attempt, MASTER)
        first = _workflow_reporting_events(store)[0]
        assert first["eventType"] == "work.status" and first["detail"]["stateSequence"] == 1
        with store.transaction() as db:
            state = store.get_locked(db, product)
            state["leaseUntil"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(timespec="seconds")
            store.put_locked(db, state)
        next_attempt = str(uuid4())
        service.claim(product, None, next_attempt, MASTER)
        rows = _workflow_reporting_events(store)
        assert [row["status"] for row in rows] == ["working", "waiting", "working"]
        assert rows[1]["attemptId"] == attempt and rows[1]["detail"]["stateSequence"] == 2
        assert rows[2]["attemptId"] == next_attempt and rows[2]["detail"]["stateSequence"] == 1
        assert rows[1]["taskId"] != rows[2]["taskId"]
        assert store.read([product])[product]["failureCount"] == 0
        # An already captured attempt still records its terminal event if the
        # sender is temporarily disabled; no network call occurs here.
        disabled = WorkflowService(engine, WorkflowStore(path, reporting_enabled=False))
        disabled.finish(product, next_attempt, "paused", "设备不可用", None, MASTER)
        assert [row["eventType"] for row in _workflow_reporting_events(store)[-2:]] == ["item.result", "work.status"]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product})


@pytest.mark.skipif(os.environ.get("PDC_RUN_REPORTING_STRESS") != "1", reason="explicit isolated stress run only")
def test_workflow_reporting_1000_products_20_concurrent_ais(engine, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import time
    from uuid import uuid4
    from app.core.security.scoped_tokens import Principal
    from app.modules.ai_workflow.service import WorkflowError, WorkflowService
    from app.modules.ai_workflow.store import WorkflowStore

    started = time.perf_counter()
    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None))
    label = uuid4().hex[:8]
    source = str(products.save_group("并发来源" + label)["group"]["groupId"])
    target = str(products.save_group("并发目标" + label)["group"]["groupId"])
    ids = ["manual:" + str(uuid4().int) for _ in range(1000)]
    actors = [Principal(f"isolated-ai-{i}", frozenset({"product.update", "group.assign"})) for i in range(20)]
    store = WorkflowStore(tmp_path / "concurrent-report.sqlite3", reporting_enabled=True)
    service = WorkflowService(engine, store)
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO products(product_id,source_platform,title,uu_json,group_id) "
                              "VALUES (:id,'douyin','并发隔离商品','{}'::jsonb,CAST(:group AS uuid))"),
                         [{"id": product, "group": source} for product in ids])

        def claim(index):
            attempt = str(uuid4())
            actor = actors[index % len(actors)]
            value = service.claim(ids[index], source, attempt, actor)
            return (attempt, actor, value["version"])

        with ThreadPoolExecutor(max_workers=20) as pool:
            claims = list(pool.map(claim, range(len(ids))))
        claimed_at = time.perf_counter()
        assert len(claims) == len(ids)
        # All competing claims for an already-leased item fail; other products
        # in the same group have already been claimed concurrently.
        def competing(_):
            try:
                service.claim(ids[0], source, str(uuid4()), actors[1])
                return "unexpected-success"
            except WorkflowError as error:
                return error.status
        with ThreadPoolExecutor(max_workers=20) as pool:
            assert list(pool.map(competing, range(20))) == [409] * 20

        def heartbeat(index):
            attempt, actor, _ = claims[index]
            return service.heartbeat(ids[index], attempt, actor)["status"]
        with ThreadPoolExecutor(max_workers=20) as pool:
            for _ in range(2):
                assert list(pool.map(heartbeat, range(len(ids)))) == ["running"] * len(ids)
        heartbeat_at = time.perf_counter()

        def finish(index):
            attempt, actor, version = claims[index]
            if index < 500:
                return service.finish(ids[index], attempt, "completed", "", target, actor, version)
            if index < 750:
                return service.finish(ids[index], attempt, "failed", "合成测试失败", None, actor)
            return service.finish(ids[index], attempt, "paused", "合成网络暂停", None, actor)
        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(finish, range(len(ids))))
        finished_at = time.perf_counter()
        assert sum(row["failureCount"] == 1 for row in results) == 250
        assert sum(row["status"] == "paused" for row in results) == 250
        # Replaying the same accepted result must not add an event or failure.
        before = len(_workflow_reporting_events(store))
        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(finish, range(0, 1000, 10)))
        after = len(_workflow_reporting_events(store))
        assert after == before
        with engine.connect() as conn:
            group_counts = dict(conn.execute(text("SELECT group_id::text,count(*) FROM products "
                "WHERE product_id=ANY(CAST(:ids AS text[])) GROUP BY group_id"), {"ids": ids}).all())
            assert group_counts == {source: 1000}
            assert sum(row.get("groupMoveIgnored") is True for row in results) == 500
            assert conn.execute(text("SELECT count(*) FROM products WHERE product_id=ANY(CAST(:ids AS text[])) "
                "AND uu_json='{}'::jsonb"), {"ids": ids}).scalar_one() == 1000
        rows = _workflow_reporting_events(store)
        assert sum(row["eventType"] == "item.result" for row in rows) == 1000
        assert not any(row["eventType"] == "item.routing" for row in rows)
        assert len({row["eventId"] for row in rows}) == len(rows)
        assert all(row["actor"] is None for row in rows)
        print(f"REPORTING_PG_STRESS products=1000 ais=20 claims=1000 conflicting_claims=20 "
              f"heartbeats=2000 completed=500 failed=250 paused=250 duplicates=100 "
              f"events={len(rows)} errors=0 claim_seconds={claimed_at-started:.2f} "
              f"heartbeat_seconds={heartbeat_at-claimed_at:.2f} result_seconds={finished_at-heartbeat_at:.2f} "
              f"total_seconds={time.perf_counter()-started:.2f}")
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": ids})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": [source, target]})


def test_ai_group_status_uses_real_group_scope_and_keeps_retry_after_deletion(engine, tmp_path):
    from uuid import uuid4
    from app.core.security.scoped_tokens import Principal
    from app.modules.ai_workflow.group_status import GroupStatusService
    from app.modules.ai_workflow.reporting import ReportingOutbox
    from app.modules.ai_workflow.service import WorkflowError
    from app.modules.ai_workflow.store import WorkflowStore

    group, event_id = str(uuid4()), str(uuid4())
    store = WorkflowStore(tmp_path / "group-status.sqlite3", reporting_enabled=True)
    service = GroupStatusService(engine, store)
    principal = Principal("group-only", frozenset({"group.read", "ai.group_status.write"}), frozenset({group}))
    params = dict(event_id=event_id, group_id=group, actor_id="muse-isolated", actor_name=None,
                  status="working", ttl_seconds=120, principal=principal)
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO product_groups(group_id,group_name) VALUES(CAST(:id AS uuid),:name)"),
                         {"id": group, "name": "隔离组状态" + uuid4().hex})
        first = service.accept(**params)
        assert first["stateSequence"] == 1
        assert service.read(group_id=group, actor_id="muse-isolated", principal=principal)["delivery"] == "pending"
        with pytest.raises(WorkflowError) as forbidden:
            service.accept(**{**params, "event_id": str(uuid4()), "group_id": str(uuid4())})
        assert forbidden.value.status == 403
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM product_groups WHERE group_id=CAST(:id AS uuid)"), {"id": group})
        assert service.accept(**params) == first
        with pytest.raises(WorkflowError) as missing:
            service.accept(**{**params, "event_id": str(uuid4())})
        assert missing.value.status == 404
        queue = ReportingOutbox(store)
        entry = queue.reserve(0)
        assert entry["eventId"] == event_id
        assert queue.finish(entry, accepted_at="2026-12-02T04:00:00Z", current=0)
        assert service.read(group_id=group, actor_id="muse-isolated", principal=principal)["delivery"] == "delivered"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM product_groups WHERE group_id=CAST(:id AS uuid)"), {"id": group})


def test_workflow_group_snapshot_atomic_complete_and_single_sampler(engine, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4
    from app.modules.ai_workflow.group_snapshot import GroupSnapshot, _detail_size
    from app.modules.ai_workflow.store import WorkflowStore

    label = uuid4().hex[:8]
    group_ids = [str(uuid4()) for _ in range(103)]
    product_ids = ["manual:" + str(uuid4().int) for _ in range(9)]
    store = WorkflowStore(tmp_path / "group-snapshot.sqlite3", reporting_enabled=True)
    sampler = GroupSnapshot(engine, store)
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO product_groups(group_id,group_name) VALUES(CAST(:id AS uuid),:name)"),
                         [{"id": group_id, "name": f"快照{label}{i:03}" + "长" * 65}
                          for i, group_id in enumerate(group_ids)])
            conn.execute(text("INSERT INTO products(product_id,source_platform,title,uu_json,group_id) "
                              "VALUES (:id,'douyin','快照隔离商品','{}'::jsonb,CAST(:group AS uuid))"),
                         [{"id": pid, "group": group_ids[i % 3]} for i, pid in enumerate(product_ids)])
        first = sampler.capture(interval=0, current=100)
        assert first["snapshotSequence"] == 1
        records = [row for row in _workflow_reporting_events(store) if row["eventType"] == "group.snapshot"]
        assert len(records) == first["partCount"] and len(records) >= 3
        assert {row["occurredAt"] for row in records} == {first["occurredAt"]}
        assert [row["detail"]["partIndex"] for row in records] == list(range(len(records)))
        assert all(row["detail"]["partCount"] == len(records) and len(row["detail"]["groups"]) <= 50
                   and _detail_size(row["detail"]) <= 16 * 1024 for row in records)
        counts = {group["id"]: group["productCount"] for row in records for group in row["detail"]["groups"]}
        assert all(counts[group_id] == (3 if i < 3 else 0) for i, group_id in enumerate(group_ids))

        # A partial SQLite write is rolled back, including the sequence.
        original_enqueue = store.enqueue_locked
        seen = 0
        def fail_second(db, payload, **kwargs):
            nonlocal seen
            if payload["eventType"] == "group.snapshot":
                seen += 1
                if seen == 2:
                    raise RuntimeError("injected snapshot failure")
            return original_enqueue(db, payload, **kwargs)
        monkeypatch.setattr(store, "enqueue_locked", fail_second)
        with pytest.raises(RuntimeError, match="snapshot failure"):
            sampler.capture(interval=0, current=101)
        monkeypatch.setattr(store, "enqueue_locked", original_enqueue)
        assert len(_workflow_reporting_events(store)) == len(records)
        second = sampler.capture(interval=0, current=102)
        assert second["snapshotSequence"] == 2

        # Concurrent schedulers share one collection lock and one due time.
        def concurrent(_):
            return sampler.capture(interval=300, current=1000)
        with ThreadPoolExecutor(max_workers=10) as pool:
            attempts = list(pool.map(concurrent, range(10)))
        created = [value for value in attempts if value is not None]
        assert len(created) == 1 and created[0]["snapshotSequence"] == 3
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": product_ids})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": group_ids})


def test_workflow_group_snapshot_rejects_changed_rls_scope(engine, tmp_path):
    from app.modules.ai_workflow.group_snapshot import GroupSnapshot, SnapshotUnavailable
    from app.modules.ai_workflow.store import WorkflowStore

    store = WorkflowStore(tmp_path / "group-rls.sqlite3", reporting_enabled=True)
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE products ENABLE ROW LEVEL SECURITY"))
        with pytest.raises(SnapshotUnavailable, match="scope_unverified"):
            GroupSnapshot(engine, store).capture(interval=0, current=100)
        db = store._open(False)
        if db is not None:
            try:
                assert db.execute("SELECT count(*) FROM workflow_reporting_outbox").fetchone()[0] == 0
            finally:
                db.close()
    finally:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE products DISABLE ROW LEVEL SECURITY"))


@pytest.mark.skipif(os.environ.get("PDC_RUN_REPORTING_STRESS") != "1", reason="explicit isolated stress run only")
def test_workflow_group_snapshot_100k_products_does_not_block_claims(engine, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import time
    from uuid import uuid4
    from app.core.security.scoped_tokens import Principal
    from app.modules.ai_workflow.group_snapshot import GroupSnapshot, _detail_size
    from app.modules.ai_workflow.service import WorkflowService
    from app.modules.ai_workflow.store import WorkflowStore

    started = time.perf_counter()
    label = uuid4().hex[:8]
    group_ids = [str(uuid4()) for _ in range(201)]
    number_base = int.from_bytes(uuid4().bytes[:8], "big") * 1_000_000
    store = WorkflowStore(tmp_path / "snapshot-100k.sqlite3", reporting_enabled=True)
    sampler = GroupSnapshot(engine, store)
    service = WorkflowService(engine, store)
    actors = [Principal(f"snapshot-ai-{i}", frozenset({"product.update", "group.assign"})) for i in range(20)]
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO product_groups(group_id,group_name) VALUES(CAST(:id AS uuid),:name)"),
                         [{"id": group_id, "name": f"大样本{label}{i:03}"} for i, group_id in enumerate(group_ids)])
            conn.execute(text("INSERT INTO products(product_id,source_platform,title,uu_json,group_id) "
                "SELECT 'manual:' || (CAST(:base AS numeric)+n)::text,'douyin','快照压力隔离商品','{}'::jsonb, "
                "(CAST(:groups AS uuid[]))[1+(n % 200)] FROM generate_series(1,100000) AS t(n)"),
                {"base": number_base, "groups": group_ids[:200]})
        inserted_at = time.perf_counter()

        def claim(n):
            before = time.perf_counter()
            result = service.claim("manual:" + str(number_base + n), group_ids[n % 200], str(uuid4()), actors[n % 20])
            return result["status"], time.perf_counter() - before
        with ThreadPoolExecutor(max_workers=21) as pool:
            snapshot_future = pool.submit(sampler.capture, interval=0, current=100)
            claims = list(pool.map(claim, range(1, 101)))
            captured = snapshot_future.result()
        sampled_at = time.perf_counter()
        assert all(status == "running" for status, _ in claims)
        records = [row for row in _workflow_reporting_events(store) if row["eventType"] == "group.snapshot"]
        assert len(records) == captured["partCount"] and len(records) >= 5
        counts = {group["id"]: group["productCount"] for row in records for group in row["detail"]["groups"]}
        assert all(counts[group_id] == 500 for group_id in group_ids[:200])
        assert counts[group_ids[-1]] == 0
        assert all(_detail_size(row["detail"]) <= 16 * 1024 for row in records)
        latencies = sorted(latency for _, latency in claims)
        print(f"REPORTING_SNAPSHOT_STRESS products=100000 groups=201 parts={len(records)} "
              f"concurrent_claims=100 claim_errors=0 claim_p95_seconds={latencies[94]:.3f} "
              f"insert_seconds={inserted_at-started:.2f} sample_and_claim_seconds={sampled_at-inserted_at:.2f}")
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id IN (SELECT 'manual:' || "
                              "(CAST(:base AS numeric)+n)::text FROM generate_series(1,100000) AS t(n))"),
                         {"base": number_base})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": group_ids})


def test_product_deletion_cascades_records_and_preserves_shared_image(engine, tmp_path):
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service

    repo = ProductRepository(engine)
    identities = [repo.create_manual("单删隔离商品"), repo.create_manual("批删隔离商品一"),
                  repo.create_manual("批删隔离商品二"), repo.create_manual("保留隔离商品")]
    shared = tmp_path / "shared.png"
    shared.write_bytes(b"shared test image")
    try:
        with engine.begin() as conn:
            for identity in identities:
                conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
                    VALUES (:id,'main',0,'shared.png','https://fixture.invalid/shared.png')"""), {"id": identity})
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test", enable_product_writes=True)
        app = create_application()
        app.dependency_overrides[get_settings] = lambda: settings
        app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            admin, rpa = {"Authorization": "Bearer admin-test"}, {"Authorization": "Bearer rpa-test"}
            assert client.post("/api/v1/products/delete", json={"productIds": [identities[0]]}).status_code == 401
            assert client.post("/api/v1/products/delete", headers=rpa, json={"productIds": [identities[0]]}).status_code == 401
            single = client.post("/api/v1/products/delete", headers=admin, json={"productIds": [identities[0]]})
            assert single.status_code == 200 and single.json() == {"deleted": [identities[0]], "missing": []}
            assert client.get(f"/rpa/v1/products/{identities[0]}/uu", headers=rpa).status_code == 404
            exported = client.post("/api/v1/products/export-uu", headers=admin,
                                   json={"productIds": [identities[0], identities[3]]})
            assert exported.status_code == 200 and exported.headers["x-export-count"] == "1"
            assert exported.headers["x-export-missing-count"] == "1"
            batch = client.post("/api/v1/products/delete", headers=admin,
                                json={"productIds": [identities[1], identities[2]]})
            assert batch.status_code == 200 and set(batch.json()["deleted"]) == set(identities[1:3])
        with engine.connect() as conn:
            for table in ("products", "product_skus", "product_images", "product_prechecks"):
                assert conn.execute(text(f"SELECT count(*) FROM {table} WHERE product_id=ANY(CAST(:ids AS text[]))"),
                                    {"ids": identities[:3]}).scalar_one() == 0
            assert conn.execute(text("SELECT count(*) FROM product_images WHERE product_id=:id"),
                                {"id": identities[3]}).scalar_one() == 1
        assert shared.read_bytes() == b"shared test image"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": identities})


def test_product_delete_role_only_needs_parent_table_delete(engine):
    role = "pdc_delete_role_test"
    repo = ProductRepository(engine)
    product_id = repo.create_manual("授权隔离商品")
    limited = None
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
            conn.exec_driver_sql(f"GRANT SELECT, DELETE ON products TO {role}")
            assert not conn.execute(text("SELECT has_table_privilege(:role, 'product_prechecks', 'DELETE')"),
                                    {"role": role}).scalar_one()
        limited = create_engine(engine.url)
        @event.listens_for(limited, "connect")
        def assume_role(connection, _record):
            with connection.cursor() as cursor:
                cursor.execute(f"SET ROLE {role}")
        assert ProductRepository(limited).delete_products([product_id]) == [product_id]
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM product_prechecks WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == 0
    finally:
        if limited is not None:
            limited.dispose()
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})
            if conn.execute(text("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=:role)"), {"role": role}).scalar_one():
                conn.exec_driver_sql(f"DROP OWNED BY {role}")
                conn.exec_driver_sql(f"DROP ROLE {role}")


def test_real_schema_attribute_values_roundtrip_to_export_and_rpa(engine, tmp_path):
    from io import BytesIO
    from unittest.mock import patch
    from zipfile import ZipFile
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.schemas import ProductEdit

    repo = ProductRepository(engine)
    product_id = repo.create_manual("属性隔离商品")
    expected = {
        "2595": [("64357", "3周岁-6周岁"), ("64359", "6周岁-8周岁")],
        "4738": [("0", "11*22*22cm")],
        "989": [("0", "普通文本尺寸")],
        "810": [("10445", "可拆卸"), ("0", "测试定制功能")],
    }
    try:
        snapshot = repo.edit_snapshot(product_id)
        repo.save_edit(product_id, ProductEdit(expectedVersion=snapshot["version"],
            category=[{"id": "1000001467", "name": "玩具"}, {"id": "1000001477", "name": "益智早教玩具"},
                      {"id": "1000001535", "name": "智力思维训练"}],
            attributes=[{"id": identity, "name": label, "values": [{"valueId": value_id, "name": name}
                         for value_id, name in expected[identity]]} for identity, label in
                        [("2595", "适用年龄"), ("4738", "规格尺寸"), ("989", "尺寸"), ("810", "功能")]]))
        actual = {item["id"]: [(value["valueId"], value["name"]) for value in item["valueItems"]]
                  for item in repo.detail(product_id)["sourceAttributes"]}
        assert actual == expected
        snapshot = repo.edit_snapshot(product_id)
        assert snapshot["category"][-1] == {"id": "1000001535", "name": "智力思维训练"}
        assert snapshot["sourceCategoryId"] == "1000001535"
        assert {item["id"]: [(value["id"], value["name"]) for value in item["values"]]
                for item in snapshot["attributes"]} == expected
        repo.save_edit(product_id, ProductEdit(expectedVersion=snapshot["version"], attributes=[
            {"id": "2685", "name": "生产企业名称", "values": [{"id": "0", "name": "隔离测试企业"}]}]))
        reread = repo.edit_snapshot(product_id)
        assert next(item for item in reread["attributes"] if item["id"] == "2685")["values"] == [
            {"id": "0", "name": "隔离测试企业"}]
        assert {item["id"]: [(value["id"], value["name"]) for value in item["values"]]
                for item in reread["attributes"] if item["id"] in expected} == expected
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_settings] = lambda: settings
        app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            rpa = client.get(f"/rpa/v1/products/{product_id}/uu", headers={"Authorization": "Bearer rpa-test"})
            exported = client.post("/api/v1/products/export-uu", headers={"Authorization": "Bearer admin-test"},
                                   json={"productIds": [product_id]})
        assert rpa.status_code == exported.status_code == 200
        with ZipFile(BytesIO(exported.content)) as archive:
            filename = next(name for name in archive.namelist() if name.startswith("UU/") and name.endswith("_UU.txt"))
            package = json.loads(archive.read(filename))
        assert package["category_properties_value"] == rpa.json()["category_properties_value"]
        for identity, values in expected.items():
            assert [(item["value_id"], item["value_name"]) for item in
                    package["category_properties_value"]["value"][identity]] == values
        with engine.connect() as conn:
            assert conn.execute(text("SELECT state FROM product_prechecks WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == "pending"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_warm_patch_shelf_life_roundtrip_to_export_and_rpa(engine, tmp_path):
    from io import BytesIO
    from unittest.mock import patch
    from zipfile import ZipFile
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.schemas import ProductEdit

    repo = ProductRepository(engine)
    product_id = repo.create_manual("保质期隔离商品")
    try:
        snapshot = repo.edit_snapshot(product_id)
        repo.save_edit(product_id, ProductEdit(expectedVersion=snapshot["version"], category=[
            {"id": "1000003462", "name": "个人护理"}, {"id": "1000003466", "name": "身体护理"},
            {"id": "1000009182", "name": "保暖贴"}], attributes=[
            {"id": "2988", "name": "保质期", "values": [{"valueId": "0", "name": "30天"}]}]))
        reread = repo.edit_snapshot(product_id)
        assert reread["category"][-1]["id"] == "1000009182"
        assert next(item for item in reread["attributes"] if item["id"] == "2988")["values"] == [
            {"id": "0", "name": "30天"}]
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_settings] = lambda: settings
        app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            rpa = client.get(f"/rpa/v1/products/{product_id}/uu", headers={"Authorization": "Bearer rpa-test"})
            exported = client.post("/api/v1/products/export-uu", headers={"Authorization": "Bearer admin-test"},
                                   json={"productIds": [product_id]})
        assert rpa.status_code == exported.status_code == 200
        with ZipFile(BytesIO(exported.content)) as archive:
            filename = next(name for name in archive.namelist() if name.startswith("UU/") and name.endswith("_UU.txt"))
            package = json.loads(archive.read(filename))
        assert package["category_properties_value"] == rpa.json()["category_properties_value"]
        assert [(item["value_id"], item["value_name"]) for item in
                package["category_properties_value"]["value"]["2988"]] == [("0", "30天")]
        with engine.connect() as conn:
            assert conn.execute(text("SELECT state FROM product_prechecks WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == "pending"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_manual_create_saves_complete_package_atomically_with_restricted_role(engine, tmp_path):
    from contextlib import contextmanager
    from decimal import Decimal
    from unittest.mock import patch as mock_patch
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.errors import ProductRequestError
    from app.modules.products.schemas import ProductEdit

    role = "manual_test_" + uuid4().hex[:12]
    seed = uuid4().hex
    title = "手动创建完整测试"
    spec = f"local-{seed}-spec"
    with engine.begin() as conn:
        conn.exec_driver_sql(f'CREATE ROLE "{role}" NOLOGIN')
        conn.exec_driver_sql(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        conn.exec_driver_sql(f'GRANT SELECT ON products, product_skus, product_images TO "{role}"')
        conn.exec_driver_sql(f'GRANT INSERT ON products, product_skus, product_images TO "{role}"')
        conn.exec_driver_sql(f'''GRANT UPDATE (uu_json, uu_sha256, title, title_status,
            category_level_1, category_level_2, category_level_3, category_level_4,
            category_path, category_leaf_id, main_image_count, detail_image_count,
            sku_image_count, sku_count, current_price_min, current_price_max) ON products TO "{role}"''')
        conn.exec_driver_sql(f'GRANT UPDATE (sku_name, current_price, image_rel_path, sort_order) ON product_skus TO "{role}"')
        conn.exec_driver_sql(f'GRANT DELETE ON product_skus, product_images TO "{role}"')

    class RestrictedEngine:
        @contextmanager
        def begin(self):
            with engine.begin() as conn:
                conn.exec_driver_sql(f'SET LOCAL ROLE "{role}"')
                yield conn

    repo = ProductRepository(RestrictedEngine())
    patch = ProductEdit(expectedVersion="0" * 64, title=title,
        category=[{"id": "100", "name": "家居"}], mainImages=["https://fixture.invalid/main.png"],
        specStructure={"groups": [{"sourceIndex": 0, "name": "颜色", "values": [
            {"id": spec, "name": "白色", "url": "https://fixture.invalid/white.png"},
            {"id": "local-blue", "name": "蓝色", "url": "https://fixture.invalid/blue.png"}]}],
            "skus": [{"sourceSpecIds": [spec], "specIds": [spec], "price": "9.90", "stock": "5", "enabled": True},
                     {"sourceSpecIds": None, "specIds": ["local-blue"], "price": "12.00", "stock": "3", "enabled": True}]})
    product_id = None
    try:
        product_id = repo.create_manual(title, seed, patch)
        with engine.connect() as conn:
            row = conn.execute(text("SELECT uu_json, category_path FROM products WHERE product_id=:id"),
                               {"id": product_id}).mappings().one()
            assert row["category_path"] == "家居"
            assert row["uu_json"]["goodsInfo"]["goodsImageList"] == ["https://fixture.invalid/main.png"]
            assert row["uu_json"]["goodsSkuInfo"]["spec_detail"]["value"][0]["stock_info"]["stock_num"] == 5
            prices = conn.execute(text("SELECT current_price FROM product_skus WHERE product_id=:id ORDER BY sort_order"),
                                  {"id": product_id}).scalars().all()
            assert prices == [Decimal("9.90"), Decimal("12.00")]
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_settings] = lambda: settings
        app.dependency_overrides[get_service] = lambda: ProductService(ProductRepository(engine), settings)
        with mock_patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            response = client.get(f"/rpa/v1/products/{product_id}/uu", headers={"Authorization": "Bearer rpa-test"})
        assert response.status_code == 200
        assert response.json()["goodsSkuInfo"]["spec_detail"]["value"][1]["stock_info"]["stock_num"] == 3
        bad_title = "失败回滚测试"
        bad = ProductEdit(expectedVersion="0" * 64, title=bad_title,
                          skus=[{"specIds": ["does-not-exist"], "price": "1.00"}])
        with pytest.raises(ProductRequestError):
            repo.create_manual(bad_title, seed, bad)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM products WHERE title=:title"),
                                {"title": bad_title}).scalar_one() == 0
    finally:
        with engine.begin() as conn:
            if product_id:
                conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})
            conn.exec_driver_sql(f'DROP OWNED BY "{role}"')
            conn.exec_driver_sql(f'DROP ROLE "{role}"')


def test_automatic_precheck_tracks_committed_package_revisions(engine):
    from app.modules.prechecks.queue import PrecheckQueue

    repo, queue = ProductRepository(engine), PrecheckQueue(engine)
    product_id = repo.create_manual("自动预检隔离商品")
    try:
        initial = queue.results([product_id])[0]
        assert initial["state"] == "pending" and initial["result"] is None
        first = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET uu_json=uu_json || '{\"testRevision\": 2}'::jsonb WHERE product_id=:id"),
                         {"id": product_id})
        assert queue.complete(first, {"status": "ready", "issues": []}) is False
        queue.retry(first)
        second = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert second["revision"] == first["revision"] + 1
        assert queue.complete(second, {"productId": product_id, "status": "needs_completion", "issues": ["商品主图"]})
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET uu_json=uu_json WHERE product_id=:id"), {"id": product_id})
        final = queue.results([product_id])[0]
        assert final["state"] == "done" and final["result"]["issues"] == ["商品主图"]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})
        assert queue.results([product_id]) == []


def test_precheck_group_rules_never_route_current_or_stale_results(engine, tmp_path):
    from uuid import uuid4
    from app.modules.prechecks.group_rules import GroupRule, GroupRules, GroupRuleStore
    from app.modules.prechecks.queue import PrecheckQueue

    repo = ProductRepository(engine)
    service = ProductService(repo, Settings(_env_file=None, data_root=tmp_path))
    label = uuid4().hex[:8]
    source = service.save_group(f"自动分组来源{label}")["group"]["groupId"]
    passed = service.save_group(f"自动分组通过{label}")["group"]["groupId"]
    incomplete = service.save_group(f"自动分组待完善{label}")["group"]["groupId"]
    product_id = repo.create_manual("自动分组隔离商品", group_id=source)
    store = GroupRuleStore(tmp_path / "precheck-rules.sqlite3")
    store.save(GroupRules(rules=[GroupRule(source=str(source), passed=str(passed), incomplete=str(incomplete))]))
    queue = PrecheckQueue(engine)

    def claim():
        return next(row for row in queue.claim(200) if row["product_id"] == product_id)

    def current():
        with engine.connect() as conn:
            return conn.execute(text("SELECT group_id, uu_json FROM products WHERE product_id=:id"),
                                {"id": product_id}).one()

    try:
        first = claim()
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET uu_json=uu_json || '{\"newRevision\": true}'::jsonb "
                              "WHERE product_id=:id"), {"id": product_id})
        before = current()
        assert queue.complete(first, {"status": "ready", "title": "隔离商品", "issues": []}) is False
        assert current() == before

        second = claim()
        assert queue.complete(second, {"status": "ready", "title": "隔离商品", "issues": []}) is True
        assert current() == before
        assert "groupRoutingMoved" not in queue.results([product_id])[0]["result"]

        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET group_id=:group_id WHERE product_id=:id"),
                         {"group_id": source, "id": product_id})
        queue.enqueue([product_id])
        assert queue.complete(claim(), {"status": "needs_completion", "issues": ["品牌未填写"]})
        assert current()[0] == source

        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET group_id=:group_id WHERE product_id=:id"),
                         {"group_id": source, "id": product_id})
        queue.enqueue([product_id])
        assert queue.complete(claim(), {"status": "failed", "issues": ["预检服务不可用"]})
        assert current()[0] == source

        with engine.begin() as conn:
            conn.execute(text("DELETE FROM product_groups WHERE group_id=:group_id"), {"group_id": passed})
        queue.enqueue([product_id])
        assert queue.complete(claim(), {"status": "ready", "issues": []})
        assert current()[0] == source
        assert "groupRoutingError" not in queue.results([product_id])[0]["result"]
        assert len(store.read().rules) == 1
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})
            conn.execute(text("DELETE FROM product_groups WHERE group_id=ANY(CAST(:ids AS uuid[]))"),
                         {"ids": [str(source), str(passed), str(incomplete)]})
        assert queue.results([product_id]) == []


def test_manual_enqueue_invalidates_an_inflight_precheck(engine):
    from app.modules.prechecks.queue import PrecheckQueue

    repo, queue = ProductRepository(engine), PrecheckQueue(engine)
    product_id = repo.create_manual("手动预检隔离商品")
    try:
        first = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        queued = queue.enqueue([product_id, "missing-product"])
        assert len(queued) == 1
        assert queued[0]["productId"] == product_id
        assert queued[0]["revision"] == first["revision"] + 1
        assert queued[0]["state"] == "pending" and queued[0]["result"] is None
        assert queue.complete(first, {"productId": product_id, "status": "ready", "issues": []}) is False
        second = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert second["revision"] == queued[0]["revision"]
        assert queue.complete(second, {"productId": product_id, "status": "ready", "issues": []}) is True
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_worker_precheck_wait_states_and_revision_fence(engine):
    from app.modules.prechecks.queue import PrecheckQueue

    repo, queue = ProductRepository(engine), PrecheckQueue(engine)
    product_id = repo.create_manual("Worker 等待隔离商品")
    try:
        first = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert queue.defer_worker(first, running=True) is True
        assert queue.results([product_id])[0]["state"] == "running"
        with engine.begin() as conn:
            conn.execute(text("UPDATE product_prechecks SET lease_until=now()-interval '1 second' WHERE product_id=:id"),
                         {"id": product_id})
        second = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert second["attempts"] == first["attempts"] + 1
        assert queue.defer_worker(first) is False
        assert queue.defer_worker(second) is True
        assert queue.results([product_id])[0]["state"] == "pending"
        with engine.begin() as conn:
            conn.execute(text("UPDATE product_prechecks SET available_at=now()-interval '1 second' WHERE product_id=:id"),
                         {"id": product_id})
        third = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert queue.defer_worker(third, running=True, waiting_result=True) is True
        waiting = queue.results([product_id])[0]
        assert waiting["state"] == "running" and waiting["waitingForWorker"] is True and waiting["error"] is None
        with engine.begin() as conn:
            conn.execute(text("UPDATE product_prechecks SET lease_until=now()-interval '1 second' WHERE product_id=:id"),
                         {"id": product_id})
        fourth = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert queue.complete(third, {"status": "ready", "issues": []}) is False
        assert queue.complete(fourth, {"status": "ready", "issues": []}) is True
        queue.enqueue([product_id])
        assert queue.defer_worker(fourth) is False
        assert queue.complete(fourth, {"status": "ready", "issues": []}) is False
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})



def test_unavailable_worker_dispatch_uses_bounded_backoff_and_can_resume(engine):
    from app.modules.prechecks.queue import PrecheckQueue

    repo, queue = ProductRepository(engine), PrecheckQueue(engine)
    product_id = repo.create_manual("设备不可用预检隔离商品")
    try:
        first = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert queue.defer_worker(first, unavailable=True) is True
        with engine.connect() as conn:
            row = conn.execute(text("""SELECT state, revision, attempts, last_error,
                extract(epoch FROM (available_at-now())) AS delay
                FROM product_prechecks WHERE product_id=:id"""), {"id": product_id}).mappings().one()
            assert row["state"] == "pending" and row["revision"] == first["revision"]
            assert row["last_error"] == "worker_dispatch_unavailable" and 10 <= row["delay"] <= 15
        waiting = queue.results([product_id])[0]
        assert waiting["state"] == "pending" and waiting["waitingForDevice"] is True and waiting["error"] is None
        assert all(item["product_id"] != product_id for item in queue.claim(100))

        with engine.begin() as conn:
            conn.execute(text("""UPDATE product_prechecks SET attempts=2000,
                available_at=now()-interval '1 second' WHERE product_id=:id"""), {"id": product_id})
        next_claim = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        during_retry = queue.results([product_id])[0]
        assert during_retry["state"] == "running" and during_retry["waitingForDevice"] is True
        assert during_retry["error"] is None
        assert queue.defer_worker(next_claim, unavailable=True) is True
        with engine.connect() as conn:
            delay = conn.execute(text("""SELECT extract(epoch FROM (available_at-now()))
                FROM product_prechecks WHERE product_id=:id"""), {"id": product_id}).scalar_one()
            assert 295 <= delay <= 300

        queued = queue.enqueue([product_id])[0]
        assert queued["revision"] == first["revision"] + 1
        restored = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert restored["revision"] == queued["revision"] and restored["attempts"] == 1
        assert queue.complete(restored, {"status": "ready", "issues": []}) is True
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_collected_pdd_auto_precheck_keeps_recommendation_for_confirmation(engine, tmp_path):
    from uuid import uuid4
    from types import SimpleNamespace
    from app.modules.prechecks.queue import PrecheckQueue
    from app.modules.prechecks.runner import PrecheckRunner

    product_id = "pdd:1234567890123456789"
    shop_id = uuid4()
    title = "完整拼多多标题" * 4
    image = "https://fixture.invalid/main.png"
    package = {"product": {"title": title}, "images": {"main": [{"url": image}]}}
    settings = Settings(data_root=tmp_path, douyin_category_lookup_enabled=True, worker_precheck_enabled=True)
    task_id, device_id = uuid4(), uuid4()
    class Central:
        def submit_worker_precheck(self, claim, category_id, actual_title, **options):
            assert category_id == "0" and actual_title == title and options["image_url"] == image
            assert options["operation"] == "predict" and options["delivery"] == "product"
            return SimpleNamespace(task_id=task_id)
    class Lookup:
        def __init__(self): self.settings = settings
    try:
        with engine.begin() as conn:
            conn.execute(text("""INSERT INTO products(product_id, source_platform, title, captured_at, uu_json)
                VALUES (:id, 'pinduoduo', :title, now(), CAST(:package AS jsonb))"""),
                {"id": product_id, "title": title, "package": json.dumps(package, ensure_ascii=False)})
            conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
                VALUES (:id,'sku-1','默认',9.90,0)"""), {"id": product_id})
            conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
                VALUES (:id,'main',0,'',:image)"""), {"id": product_id, "image": image})
        queue = PrecheckQueue(engine)
        claim = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        runner = PrecheckRunner(engine, settings)
        runner.central, runner.lookup = Central(), Lookup()
        runner.process(claim)
        context = SimpleNamespace(task_id=task_id, device_id=device_id, category_id="0", operation="predict",
                                  local_shop_id="local", platform_shop_id=str(shop_id), product_id=product_id,
                                  revision=claim["revision"])
        result = {"kind": "douyin.category_schema", "category_id": "0", "device_id": str(device_id),
                  "local_shop_id": "local", "platform_shop_id": str(shop_id), "operation": "predict",
                  "http_status": 200, "platform_code": 0, "data": {"predict_cid": "102",
                  "candidate_category_details": [{"first_cid": "100", "first_cname": "居家",
                    "second_cid": "102", "second_cname": "收纳架", "deleted": False, "forbidden_status": 0}]}}
        assert runner.accept_worker_delivery(context, SimpleNamespace(status="success", result=result), "a" * 64)
        record = queue.results([product_id])[0]
        assert record["state"] == "done" and record["result"]["status"] == "needs_category"
        assert record["result"]["prediction"]["recommendedId"] == "102"
        assert ProductRepository(engine).detail(product_id)["targetCategory"] == []
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_product_writes_do_not_require_direct_queue_insert_permission(engine):
    role = "pdc_precheck_writer_test"
    product_id = "pdd:1234567890123456790"
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
            conn.exec_driver_sql(f"GRANT INSERT ON products TO {role}")
            assert not conn.execute(text("SELECT has_table_privilege(:role, 'product_prechecks', 'INSERT')"),
                                    {"role": role}).scalar_one()
            conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
            conn.execute(text("""INSERT INTO products(product_id,source_platform,title,uu_json)
                VALUES (:id,'pinduoduo','权限测试','{}'::jsonb)"""), {"id": product_id})
            conn.exec_driver_sql("RESET ROLE")
            assert conn.execute(text("SELECT state FROM product_prechecks WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == "pending"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})
            if conn.execute(text("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=:role)"), {"role": role}).scalar_one():
                conn.exec_driver_sql(f"DROP OWNED BY {role}")
                conn.exec_driver_sql(f"DROP ROLE {role}")


@pytest.mark.parametrize("legacy", [False, True])
def test_prediction_reads_pdd_package_from_postgres_without_changing_it(engine, tmp_path, legacy):
    from uuid import uuid4
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.category_lookup.api import get_central, get_lookup
    from app.modules.central.client import CentralShop
    from app.modules.products.api import get_service

    product_id = "pdd:3760269504500859111"
    title = "拼多多完整标题" * 12
    package = {"product": {"title": title}, "images": {"main": [{"url": "https://fixture.invalid/main.png"}]}}
    if legacy:
        package = {"goodsInfo": {"goodsName": title, "goodsImageList": ["https://fixture.invalid/main.png"]}}
    with engine.begin() as conn:
        original = conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": product_id}).scalar_one()
        conn.execute(text("UPDATE products SET uu_json=CAST(:package AS jsonb) WHERE product_id=:id"),
                     {"id": product_id, "package": json.dumps(package, ensure_ascii=False)})
        before = conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": product_id}).scalar_one()
    settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test",
                        douyin_category_lookup_enabled=True, worker_precheck_enabled=True)
    shop_id = uuid4()
    class Central:
        def list_shops(self):
            return [CentralShop(shop_id=shop_id, display_name="测试店", platform="douyin", session_status="valid")]
    class Lookup:
        def __init__(self): self.settings = settings
        def predict(self, session, actual_title, image_url):
            assert actual_title == title and image_url == "https://fixture.invalid/main.png"
            return {"recommendedId": None, "candidates": []}
    app = create_application()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_service] = lambda: ProductService(ProductRepository(engine), settings)
    app.dependency_overrides[get_central] = lambda: Central()
    app.dependency_overrides[get_lookup] = lambda: Lookup()
    try:
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            result = client.post("/api/v1/category-lookup/predict", json={"productId": product_id},
                                 headers={"Authorization": "Bearer admin-test"})
            assert result.status_code == 200 and result.json()["status"] == "no_recommendation"
        with engine.connect() as conn:
            assert conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == before
    finally:
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET uu_json=CAST(:package AS jsonb) WHERE product_id=:id"),
                         {"id": product_id, "package": original})


@pytest.mark.parametrize("legacy", [False, True])
def test_pdd_target_category_and_attributes_round_trip_without_changing_source(engine, tmp_path, legacy):
    import hashlib
    from app.modules.products.schemas import ProductEdit

    product_id = "pdd:3760269504500859111"
    package = {"product": {"title": "收纳盒", "categoryIds": ["77"],
                           "properties": [{"key": "产地", "values": ["中国大陆"], "propertyId": "482"}]}, "images": {"main": [], "detail": []},
               "skus": [{"skuId": "100", "onSale": False}]}
    if legacy:
        package = {"goodsInfo": {"goodsName": "收纳盒", "catId1": "77", "goodsImageList": []},
                   "goodsSkuInfo": {"spec_detail": {"value": [{"sku_status": False}]}},
                   "goodsDetailInfo": {"detail_imgs": [], "product_format": [{"format": [
                       {"property_id": "482", "name": "产地", "message": [{"desc": "中国大陆"}]}]}]}}
    with engine.begin() as conn:
        original = conn.execute(text("SELECT uu_json::text, title_status, category_path FROM products WHERE product_id=:id"),
                                {"id": product_id}).one()
        conn.execute(text("UPDATE products SET uu_json=CAST(:package AS jsonb) WHERE product_id=:id"),
                     {"id": product_id, "package": json.dumps(package, ensure_ascii=False)})
        initial = conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"), {"id": product_id}).scalar_one()
    try:
        repo = ProductRepository(engine)
        edit = ProductEdit(expectedVersion=hashlib.sha256(initial.encode()).hexdigest(),
            category=[{"id": "10", "name": "家居"}, {"id": "11", "name": "收纳"}],
            attributes=[{"id": "12", "name": "材质", "values": [{"valueId": "13", "name": "塑料"}]}])
        repo.save_edit(product_id, edit)
        detail = repo.detail(product_id)
        assert detail["targetCategory"] == [{"id": "10", "name": "家居"}, {"id": "11", "name": "收纳"}]
        snapshot = repo.edit_snapshot(product_id)
        assert snapshot["category"] == detail["targetCategory"]
        assert snapshot["attributes"] == [{"id": "12", "name": "材质", "values": [{"id": "13", "name": "塑料"}]}]
        listed = repo.list(parse_product_list_options({"productId": product_id}))["items"][0]
        assert listed["target_category_path"] == "家居 → 收纳"
        assert detail["sourceAttributes"] == [{"id": "482", "name": "产地", "values": ["中国大陆"],
                                                "valueItems": [{"valueId": "0", "name": "中国大陆"}]}]
        assert detail["targetAttributes"] == [{"id": "12", "name": "材质", "values": ["塑料"],
                                                "valueItems": [{"valueId": "13", "name": "塑料"}]}]
        assert detail["product"]["category_path"] == original.category_path
        saved = json.loads(repo.export_rows([product_id])[0]["uu_text"])
        assert all(saved[key] == value for key, value in package.items())
        assert saved["douyinTarget"]["attributes"]["12"]["values"][0]["valueId"] == "13"
        # The repository hashes PostgreSQL's JSON text, not Python's serialization.
        with engine.connect() as conn:
            version = hashlib.sha256(conn.execute(text("SELECT uu_json::text FROM products WHERE product_id=:id"),
                                                 {"id": product_id}).scalar_one().encode()).hexdigest()
        repo.save_edit(product_id, ProductEdit(expectedVersion=version,
            attributes=[{"id": "12", "name": "材质", "values": []}]))
        assert repo.detail(product_id)["targetAttributes"] == [{"id": "12", "name": "材质", "values": [],
                                                                 "valueItems": []}]
    finally:
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET uu_json=CAST(:package AS jsonb), title_status=:status WHERE product_id=:id"),
                         {"id": product_id, "package": original[0], "status": original[1]})


def test_rpa_group_list_uses_real_postgres_and_preserves_uu(engine, tmp_path):
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service

    repo = ProductRepository(engine)
    group_service = ProductService(repo, Settings(data_root=tmp_path))
    group = group_service.save_group("RPA 测试分组")["group"]
    try:
        group_service.assign_group(["3760269504500859111", "pdd:3760269504500859111"], group["groupId"])
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_settings] = lambda: settings
        # Auth reads the cached configuration directly, so explicitly seed it for this isolated test.
        from unittest.mock import patch
        with patch("app.core.security.access.get_settings", return_value=settings):
            app.dependency_overrides[get_service] = lambda: group_service
            with TestClient(app) as client:
                auth = {"Authorization": "Bearer rpa-test"}
                page = client.get(f"/rpa/v1/product-groups/{group['groupId']}/products?limit=1", headers=auth).json()
                assert page["total"] == 2
                second = client.get(f"/rpa/v1/product-groups/{group['groupId']}/products?limit=1&offset=1", headers=auth).json()
                assert page["items"][0]["product_id"] != second["items"][0]["product_id"]
                response = client.get("/rpa/v1/products/3760269504500859111/uu", headers=auth)
                assert response.status_code == 200
                assert response.json()["goodsInfo"]["productId"] == "3760269504500859111"
                assert len(response.headers["x-uu-sha256"]) == 64
    finally:
        group_service.delete_group(group["groupId"])


def test_list_and_count_share_snapshot_under_concurrent_insert(engine):
    injected = False
    def after_cursor(conn, cursor, statement, parameters, context, executemany):
        nonlocal injected
        if not injected and "SELECT p.product_id" in statement:
            injected = True
            with engine.begin() as writer:
                writer.execute(text("INSERT INTO products(product_id,title) VALUES ('9999999999999999999','并发商品')"))
    with engine.connect() as conn:
        before = conn.execute(text("SELECT count(*) FROM products")).scalar_one()
    event.listen(engine, "after_cursor_execute", after_cursor)
    try:
        result = ProductRepository(engine).list(parse_product_list_options({}))
        assert result["total"] == before and len(result["items"]) == before
    finally:
        event.remove(engine, "after_cursor_execute", after_cursor)
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id='9999999999999999999'"))


def test_group_crud_preserves_products_skus_uu_and_files(engine, tmp_path):
    repo = ProductRepository(engine)
    service = ProductService(repo, Settings(data_root=tmp_path))
    with engine.connect() as conn:
        before = conn.execute(text("SELECT product_id, uu_json, raw_rel_path FROM products ORDER BY product_id")).all()
    created = service.save_group("测试分组")['group']
    with pytest.raises(GroupNameConflict):
        service.save_group("测试分组")
    service.assign_group(["3760269504500859111"], created["groupId"])
    renamed = service.save_group("重命名分组", created["groupId"])["group"]
    assert renamed["productCount"] == 1
    assert repo.list(parse_product_list_options({"groupId": str(created["groupId"])}))["total"] == 1
    assert service.delete_group(created["groupId"])["deleted"]["productCount"] == 1
    assert repo.detail("3760269504500859111")["product"]["group_id"] is None
    with engine.connect() as conn:
        after = conn.execute(text("SELECT product_id, uu_json, raw_rel_path FROM products ORDER BY product_id")).all()
        assert conn.execute(text("SELECT count(*) FROM product_skus")).scalar_one() == 1
        indexes = conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename='products'")).scalars().all()
    assert before == after
    assert "products_search_trgm_idx" in indexes and "products_captured_at_idx" in indexes


def test_image_only_save_preserves_completed_precheck_but_relevant_edits_queue(engine):
    from app.modules.products.schemas import ProductEdit

    repo = ProductRepository(engine)
    product_id = repo.create_manual("图片预检隔离商品")
    try:
        snapshot = repo.edit_snapshot(product_id)
        repo.save_edit(product_id, ProductEdit(expectedVersion=snapshot["version"],
            category=[{"id": "100", "name": "测试类目"}], mainImages=["https://fixture.invalid/old.png"]))
        with engine.begin() as conn:
            conn.execute(text("""UPDATE product_prechecks SET state='done', attempts=2,
                result=CAST(:result AS jsonb), lease_until=NULL, last_error=NULL WHERE product_id=:id"""),
                {"id": product_id, "result": json.dumps({"productId": product_id, "status": "ready",
                    "issues": [], "issueDetails": [], "_worker_receipt": {"sha256": "test"}})})
            before = dict(conn.execute(text("""SELECT revision,state,attempts,result,updated_at FROM product_prechecks
                WHERE product_id=:id"""), {"id": product_id}).mappings().one())
        snapshot = repo.edit_snapshot(product_id)
        spec_id = snapshot["specImages"][0]["id"]
        saved = repo.save_edit(product_id, ProductEdit(expectedVersion=snapshot["version"],
            mainImages=["https://fixture.invalid/new.png"], detailImages=["https://fixture.invalid/detail.png"],
            specImages=[{"specId": spec_id, "url": "https://fixture.invalid/sku.png"}]))
        with engine.connect() as conn:
            after = dict(conn.execute(text("""SELECT revision,state,attempts,result,updated_at FROM product_prechecks
                WHERE product_id=:id"""), {"id": product_id}).mappings().one())
        assert saved["precheckRevision"] == before["revision"] and after == before
        exported = json.loads(repo.export_rows([product_id])[0]["uu_text"])
        assert exported["goodsInfo"]["goodsImageList"] == ["https://fixture.invalid/new.png"]
        assert repo.detail(product_id)["product"]["main_image_url"] == "https://fixture.invalid/new.png"

        # Stock changes do not affect the current checks; prices do.
        stock_save = repo.save_edit(product_id, ProductEdit(expectedVersion=saved["version"],
            skus=[{"specIds": [spec_id], "stock": 17}]))
        assert stock_save["precheckRevision"] == before["revision"]
        assert json.loads(repo.export_rows([product_id])[0]["uu_text"])["goodsSkuInfo"]["spec_detail"]["value"][0]["stock_info"]["stock_num"] == 17
        price_save = repo.save_edit(product_id, ProductEdit(expectedVersion=stock_save["version"],
            skus=[{"specIds": [spec_id], "price": "9.90"}]))
        assert price_save["precheckRevision"] == before["revision"] + 1
        with engine.begin() as conn:
            assert conn.execute(text("SELECT state FROM product_prechecks WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == "pending"
            conn.execute(text("""UPDATE product_prechecks SET state='done', result=CAST(:result AS jsonb)
                WHERE product_id=:id"""), {"id": product_id, "result": json.dumps({"status": "ready", "issues": []})})
        # Title changes matter and must advance the revision exactly once.
        title_save = repo.save_edit(product_id, ProductEdit(expectedVersion=price_save["version"], title="修改后的标题"))
        assert title_save["precheckRevision"] == before["revision"] + 2
        with engine.begin() as conn:
            conn.execute(text("UPDATE product_prechecks SET state='running', attempts=1 WHERE product_id=:id"),
                         {"id": product_id})
        # An in-flight check is never resurrected after a new save.
        pending_save = repo.save_edit(product_id, ProductEdit(expectedVersion=title_save["version"],
            detailImages=["https://fixture.invalid/detail2.png"]))
        assert pending_save["precheckRevision"] == before["revision"] + 3
        with engine.begin() as conn:
            conn.execute(text("""UPDATE product_prechecks SET state='done', result=CAST(:result AS jsonb)
                WHERE product_id=:id"""), {"id": product_id, "result": json.dumps({"status": "ready", "issues": []})})
        # Removing the last main image affects a check and must be requeued.
        removed = repo.save_edit(product_id, ProductEdit(expectedVersion=pending_save["version"], mainImages=[]))
        assert removed["precheckRevision"] == before["revision"] + 4
        with engine.connect() as conn:
            assert conn.execute(text("SELECT state FROM product_prechecks WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == "pending"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_edit_updates_same_database_package_rpa_reads_and_rejects_stale_version(engine, tmp_path):
    import hashlib
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.errors import ProductEditConflict
    from app.modules.products.export import current_uu_bytes
    from app.modules.products.schemas import ProductEdit

    identity = "9999999999999999911"
    package = {"goodsId": identity, "goodsInfo": {"goodsName": "旧标题", "catId1": "1", "catId2": "0",
               "catId3": "0", "catId4": "0", "goodsImageList": ["https://example.test/a", "https://example.test/b"]},
               "goodsDetailInfo": {"detail_imgs": [], "detail_imgs_new": []},
               "goodsSkuInfo": {"spec_detail": {"value": [{"sku_status": False}]}}}
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id,source_platform,source_product_id,title,uu_json)
            VALUES (:id,'douyin',:id,'旧标题',CAST(:package AS jsonb))"""), {"id": identity, "package": json.dumps(package)})
        for index, url in enumerate(package["goodsInfo"]["goodsImageList"]):
            conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
                VALUES (:id,'main',:position,'',:url)"""), {"id": identity, "position": index, "url": url})
    try:
        repo = ProductRepository(engine)
        version = repo.edit_snapshot(identity)["version"]
        edit = ProductEdit(expectedVersion=version, title="新的商品", mainImages=["https://example.test/b"])
        new_version = repo.save_edit(identity, edit)["version"]
        with pytest.raises(ProductEditConflict):
            repo.save_edit(identity, edit)
        exported, source = current_uu_bytes(repo.export_rows([identity])[0], 1_000_000)
        saved = json.loads(exported)
        assert source == "database" and new_version != version
        assert saved["goodsInfo"]["goodsName"] == "新的商品"
        assert saved["goodsInfo"]["goodsImageList"] == ["https://example.test/b"]
        assert saved["goodsSkuInfo"] == package["goodsSkuInfo"]
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            response = client.get(f"/rpa/v1/products/{identity}/uu", headers={"Authorization": "Bearer rpa-test"})
            assert response.status_code == 200 and response.content == exported
            assert response.headers["x-uu-sha256"] == hashlib.sha256(exported).hexdigest()
            assert client.patch(f"/api/v1/products/{identity}", headers={"Authorization": "Bearer rpa-test"},
                                json={"expectedVersion": new_version, "title": "越权"}).status_code == 401
        detail = repo.detail(identity)
        assert detail["product"]["title"] == "新的商品"
        assert [image["source_url"] for image in detail["images"]] == ["https://example.test/b"]
        assert detail["product"]["main_image_count"] == 1
        assert "商品库已修改" in detail["product"]["title_status"]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": identity})


def test_sku_changes_and_image_are_consistent_in_database_package_and_projections(engine):
    from app.modules.products.export import current_uu_bytes
    from app.modules.products.schemas import ProductEdit

    identity = "9999999999999999912"
    package = {"goodsId": identity, "goodsInfo": {"goodsName": "SKU 测试", "skuInfoMap": {
        "11_21": {"sku_id": "1001", "extra_business_info": '{"first_price":{"left_price_num":1200}}'},
        "12_22": {"sku_id": "1002", "extra_business_info": '{"first_price":{"left_price_num":1600}}'}}},
        "goodsSkuInfo": {"sku_detail": [{"name": "颜色", "spec_item_list": [
            {"spec_item_id": "11", "name": "黑色", "big_pic": "https://example.test/old"},
            {"spec_item_id": "12", "name": "白色", "big_pic": ""}]}],
            "spec_detail": {"value": [
                {"spec_detail_ids": ["11", "21"], "price": "12", "sku_status": True, "stock_info": {"stock_num": 5}},
                {"spec_detail_ids": ["12", "22"], "price": "16", "sku_status": False, "stock_info": {"stock_num": 0}}]}},
        "spec_detail_value": {"value": [{"name": "颜色", "spec_values": [
            {"id": "11", "name": "黑色", "img_url": ""},
            {"id": "12", "name": "白色", "img_url": ""}]}]}}
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id,source_platform,source_product_id,title,uu_json,sku_count)
            VALUES (:id,'douyin',:id,'SKU 测试',CAST(:package AS jsonb),2)"""), {"id": identity, "package": json.dumps(package)})
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
            VALUES (:id,'1001','黑色',12,0),(:id,'1002','白色',16,1)"""), {"id": identity})
    try:
        repo = ProductRepository(engine)
        snapshot = repo.edit_snapshot(identity)
        assert snapshot["specImages"][0]["url"] == "https://example.test/old"
        assert snapshot["skus"][1]["enabled"] is False
        edit = ProductEdit(expectedVersion=snapshot["version"],
            skus=[{"specIds": ["11", "21"], "price": "19.90", "stock": 7},
                  {"specIds": ["12", "22"], "delete": True}],
            specImages=[{"specId": "11", "url": "https://example.test/new"}])
        repo.save_edit(identity, edit)
        body, _ = current_uu_bytes(repo.export_rows([identity])[0], 1_000_000)
        saved = json.loads(body)
        assert saved["goodsSkuInfo"]["spec_detail"]["value"] == [
            {"price": "19.90", "sku_status": True, "stock_info": {"stock_num": 7}, "spec_detail_ids": ["11", "21"]}]
        assert saved["goodsSkuInfo"]["sku_detail"][0]["spec_item_list"][0]["big_pic"] == "https://example.test/new"
        assert set(saved["goodsInfo"]["skuInfoMap"]) == {"11_21"}
        detail = repo.detail(identity)
        assert detail["product"]["sku_count"] == 1
        assert str(detail["skus"][0]["current_price"]) == "19.90" and len(detail["skus"]) == 1
        assert [image["source_url"] for image in detail["images"]] == ["https://example.test/new"]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": identity})


def test_pdd_spec_image_replacement_preserves_other_skus_and_unmapped_images(engine, tmp_path):
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.errors import ProductRequestError
    from app.modules.products.export import current_uu_bytes
    from app.modules.products.schemas import ProductEdit

    identity = "pdd:9999999999999999915"
    package = {"goodsInfo": {"goodsName": "拼多多规格图测试", "skuInfoMap": {
        "11": {"sku_id": "1001"}, "12": {"sku_id": "1002"}}},
        "spec_detail_value": {"value": [{"name": "颜色", "spec_values": [
            {"id": "11", "name": "黑色", "img_url": "https://example.test/black"},
            {"id": "12", "name": "白色", "img_url": "https://example.test/white"}]}]},
        "goodsSkuInfo": {"sku_detail": [{"name": "颜色", "spec_item_list": [
            {"spec_item_id": "11", "big_pic": "https://example.test/black"},
            {"spec_item_id": "12", "big_pic": "https://example.test/white"}]}],
            "spec_detail": {"value": [{"spec_detail_ids": ["11"], "price": "2", "sku_status": False},
                                       {"spec_detail_ids": ["12"], "price": "3", "sku_status": True}]}},
        "unknown": {"keep": True}}
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id,source_platform,source_product_id,title,uu_json,sku_count)
            VALUES (:id,'pinduoduo','9999999999999999915','隔离商品',CAST(:package AS jsonb),2)"""),
            {"id": identity, "package": json.dumps(package, ensure_ascii=False)})
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,image_rel_path,sort_order)
            VALUES (:id,'1001','黑色',2,'black-file',0),(:id,'1002','白色',3,'white-file',1)"""), {"id": identity})
        conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url) VALUES
            (:id,'sku',0,'black-file','https://example.test/black'),
            (:id,'sku',1,'white-file','https://example.test/white'),
            (:id,'sku',2,'other-file','https://example.test/unmapped'),
            (:id,'sku',3,'local-only-file',''),
            (:id,'sku',4,'duplicate-file','https://example.test/white')"""), {"id": identity})
    try:
        repo = ProductRepository(engine)
        snapshot = repo.edit_snapshot(identity)
        assert snapshot["specImagesEditable"] is True
        repo.save_edit(identity, ProductEdit(expectedVersion=snapshot["version"],
            specImages=[{"specId": "11", "url": "https://example.test/new"}]))
        detail = repo.detail(identity)
        image_rows = [image for image in detail["images"] if image["image_type"] == "sku"]
        assert [(row["source_url"], row["rel_path"]) for row in image_rows] == [
            ("https://example.test/new", ""), ("https://example.test/white", "white-file"),
            ("https://example.test/unmapped", "other-file"), ("", "local-only-file"),
            ("https://example.test/white", "duplicate-file")]
        assert [sku["image_rel_path"] for sku in detail["skus"]] == ["", "white-file"]
        exported, _ = current_uu_bytes(repo.export_rows([identity])[0], 1_000_000)
        result = json.loads(exported)
        assert result["spec_detail_value"]["value"][0]["spec_values"][0]["img_url"] == "https://example.test/new"
        assert result["spec_detail_value"]["value"][0]["spec_values"][1]["img_url"] == "https://example.test/white"
        assert result["goodsSkuInfo"]["spec_detail"] == package["goodsSkuInfo"]["spec_detail"]
        assert result["goodsInfo"] == package["goodsInfo"] and result["unknown"] == package["unknown"]
        settings = Settings(_env_file=None, data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            response = client.get(f"/rpa/v1/products/{identity}/uu", headers={"Authorization": "Bearer rpa-test"})
            assert response.status_code == 200 and response.content == exported
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM product_skus WHERE product_id=:id AND sku_id='1002'"), {"id": identity})
        unsafe = repo.edit_snapshot(identity)
        assert unsafe["specImagesEditable"] is False
        with pytest.raises(ProductRequestError):
            repo.save_edit(identity, ProductEdit(expectedVersion=unsafe["version"],
                specImages=[{"specId": "11", "url": "https://example.test/rejected"}]))
        after, _ = current_uu_bytes(repo.export_rows([identity])[0], 1_000_000)
        assert after == exported
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": identity})


def test_uploaded_image_urls_round_trip_through_postgres_and_rpa(engine, tmp_path):
    import base64
    from unittest.mock import patch
    from urllib.parse import urlsplit

    from fastapi.testclient import TestClient
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.schemas import ProductEdit

    image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/CZYAAAAASUVORK5CYII=")
    settings = Settings(_env_file=None, api_token="admin-test", rpa_api_token="rpa-test", enable_product_writes=True,
                        image_storage_dir=tmp_path, image_public_base_url="https://images.example.test")
    repo = ProductRepository(engine)
    product_id = repo.create_manual("图片上传隔离商品")
    app = create_application()
    app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
    try:
        with patch("app.core.security.access.get_settings", return_value=settings), \
             patch("app.modules.product_images.api.get_settings", return_value=settings), TestClient(app) as client:
            uploaded = client.post('/api/v1/product-images', content=image,
                                   headers={"Authorization": "Bearer admin-test", "Content-Type": "image/png"})
            assert uploaded.status_code == 201
            url = uploaded.json()["url"]
            snapshot = repo.edit_snapshot(product_id)
            spec_id = snapshot["specImages"][0]["id"]
            repo.save_edit(product_id, ProductEdit(expectedVersion=snapshot["version"], mainImages=[url], detailImages=[url],
                                                  specImages=[{"specId": spec_id, "url": url}]))
            response = client.get(f"/rpa/v1/products/{product_id}/uu", headers={"Authorization": "Bearer rpa-test"})
            assert response.status_code == 200
            package = response.json()
            assert package["goodsInfo"]["goodsImageList"] == [url]
            assert package["goodsDetailInfo"]["detail_imgs"][0]["url_list"] == [url]
            assert package["goodsSkuInfo"]["sku_detail"][0]["spec_item_list"][0]["big_pic"] == url
            assert client.get(urlsplit(url).path).content == image
        assert [x["source_url"] for x in repo.detail(product_id)["images"]].count(url) == 3
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_moved_spec_image_group_is_visible_to_rpa_without_losing_off_sale_skus(engine, tmp_path):
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.schemas import ProductEdit

    identity = "9999999999999999913"
    package = {"goodsId": identity, "goodsInfo": {"goodsName": "SKU 测试", "skuInfoMap": {
        "11_21": {"sku_id": "1001"}, "11_22": {"sku_id": "1002"}, "12_22": {"sku_id": "1003"}}},
        "goodsSkuInfo": {"sku_detail": [
            {"name": "颜色", "spec_item_list": [{"spec_item_id": "11", "big_pic": "https://example.test/black"},
                                              {"spec_item_id": "12", "big_pic": ""}]},
            {"name": "款式", "spec_item_list": [{"spec_item_id": "21", "big_pic": ""},
                                              {"spec_item_id": "22", "big_pic": "", "small_pic": "https://example.test/short"}]}],
            "spec_detail": {"value": [{"spec_detail_ids": ["11", "21"], "price": "12", "sku_status": True},
                                       {"spec_detail_ids": ["11", "22"], "price": "13", "sku_status": True},
                                       {"spec_detail_ids": ["12", "22"], "price": "16", "sku_status": False}]}},
        "spec_detail_value": {"value": [
            {"name": "颜色", "spec_values": [{"id": "11", "name": "黑色", "img_url": "https://example.test/black"},
                                           {"id": "12", "name": "白色", "img_url": ""}]},
            {"name": "款式", "spec_values": [{"id": "21", "name": "长款", "img_url": ""},
                                           {"id": "22", "name": "短款", "img_url": ""}]}]}}
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id,source_platform,source_product_id,title,uu_json,sku_count)
            VALUES (:id,'douyin',:id,'SKU 测试',CAST(:package AS jsonb),3)"""),
            {"id": identity, "package": json.dumps(package)})
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
            VALUES (:id,'1001','黑色长款',12,0),(:id,'1002','黑色短款',13,1),(:id,'1003','白色短款',16,2)"""),
            {"id": identity})
    try:
        repo = ProductRepository(engine)
        snapshot = repo.edit_snapshot(identity)
        assert snapshot["specGroups"][1]["movable"] is True
        assert snapshot["specGroups"][1]["values"][1]["url"] == "https://example.test/short"
        repo.save_edit(identity, ProductEdit(expectedVersion=snapshot["version"], specImageGroupIndex=1,
            specImages=[{"specId": "21", "url": "https://example.test/long"}]))
        refreshed = repo.edit_snapshot(identity)
        assert [group["name"] for group in refreshed["specGroups"]] == ["款式", "颜色"]
        assert refreshed["skus"][-1]["enabled"] is False
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            response = client.get(f"/rpa/v1/products/{identity}/uu", headers={"Authorization": "Bearer rpa-test"})
            assert response.status_code == 200
            saved = response.json()
        assert saved["goodsSkuInfo"]["sku_detail"][0]["spec_item_list"][0]["big_pic"] == "https://example.test/long"
        assert [row["spec_detail_ids"] for row in saved["goodsSkuInfo"]["spec_detail"]["value"]] == [
            ["21", "11"], ["22", "11"], ["22", "12"]]
        assert saved["goodsSkuInfo"]["spec_detail"]["value"][-1]["sku_status"] is False
        assert [image["source_url"] for image in repo.detail(identity)["images"]] == [
            "https://example.test/long", "https://example.test/short"]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": identity})


def test_spec_structure_save_updates_postgres_projection_and_rpa_payload(engine, tmp_path):
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.core.config import get_settings
    from app.main import create_application
    from app.modules.products.api import get_service
    from app.modules.products.schemas import ProductEdit

    identity = "9999999999999999914"
    package = {"goodsId": identity, "goodsInfo": {"goodsName": "规格测试", "skuInfoMap": {
        "11": {"sku_id": "1001"}, "12": {"sku_id": "1002"}}},
        "goodsSkuInfo": {"sku_detail": [{"name": "颜色", "spec_item_list": [
            {"spec_item_id": "11", "name": "黑", "big_pic": "https://example.test/black"},
            {"spec_item_id": "12", "name": "白", "big_pic": ""}]}],
            "spec_detail": {"value": [
                {"spec_detail_ids": ["11"], "price": "12", "sku_status": True, "stock_info": {"stock_num": 5}},
                {"spec_detail_ids": ["12"], "price": "16", "sku_status": False, "stock_info": {"stock_num": 0}}]}},
        "spec_detail_value": {"value": [{"name": "颜色", "spec_values": [
            {"id": "11", "name": "黑", "img_url": "https://example.test/black"},
            {"id": "12", "name": "白", "img_url": ""}]}]}}
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id,source_platform,source_product_id,title,uu_json,sku_count)
            VALUES (:id,'douyin',:id,'规格测试',CAST(:package AS jsonb),2)"""),
            {"id": identity, "package": json.dumps(package)})
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,image_rel_path,sort_order)
            VALUES (:id,'1001','黑',12,'sku/black.jpg',0),(:id,'1002','白',16,'',1)"""), {"id": identity})
        conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
            VALUES (:id,'sku',0,'sku/black.jpg','https://example.test/black')"""), {"id": identity})
    try:
        repo = ProductRepository(engine)
        snapshot = repo.edit_snapshot(identity)
        edit = ProductEdit(expectedVersion=snapshot["version"], specStructure={
            "groups": [{"sourceIndex": 0, "name": "颜色", "values": [
                {"id": "11", "name": "深黑", "url": "https://example.test/black"},
                {"id": "12", "name": "白"}, {"id": "local-red", "name": "红", "url": "https://example.test/red"}]}],
            "skus": [{"sourceSpecIds": ["11"], "specIds": ["11"], "price": "12", "stock": "5", "enabled": True},
                     {"sourceSpecIds": ["12"], "specIds": ["12"], "price": "16", "stock": "0", "enabled": False},
                     {"specIds": ["local-red"], "price": "20", "stock": "2", "enabled": True}]})
        repo.save_edit(identity, edit)
        refreshed = repo.edit_snapshot(identity)
        assert len(refreshed["skus"]) == 3
        assert refreshed["skus"][1]["skuId"] == "1002" and refreshed["skus"][1]["enabled"] is False
        assert refreshed["skus"][2]["skuId"].startswith("local-")
        detail = repo.detail(identity)
        assert detail["product"]["sku_count"] == 3
        assert [sku["sku_id"] for sku in detail["skus"]][:2] == ["1001", "1002"]
        assert detail["skus"][0]["sku_name"] == "颜色: 深黑"
        assert detail["skus"][0]["image_rel_path"] == "sku/black.jpg"
        assert [image["source_url"] for image in detail["images"]] == ["https://example.test/black", "https://example.test/red"]
        settings = Settings(data_root=tmp_path, api_token="admin-test", rpa_api_token="rpa-test")
        app = create_application()
        app.dependency_overrides[get_service] = lambda: ProductService(repo, settings)
        with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
            response = client.get(f"/rpa/v1/products/{identity}/uu", headers={"Authorization": "Bearer rpa-test"})
            assert response.status_code == 200
            saved = response.json()
        assert saved["goodsInfo"]["skuInfoMap"]["12"]["sku_id"] == "1002"
        assert "sku_id" not in saved["goodsInfo"]["skuInfoMap"]["local-red"]
        assert saved["goodsSkuInfo"]["spec_detail"]["value"][-1]["stock_info"]["stock_num"] == 2
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": identity})


def test_no_brand_batch_updates_only_brand_and_preserves_later_manual_choice(engine):
    product_id = "1234567890123456799"
    package = {
        "goodsInfo": {"goodsName": "品牌隔离测试", "catId4": "1000008074"},
        "category_properties_value": {"value": {
            "100": [{"k": "材质", "value_id": "7", "value_name": "棉"}],
            "1687": [{"k": "品牌", "value_id": "other", "value_name": "其他品牌"}],
        }},
        "unrelated": {"keep": [1, 2, 3]},
    }
    selection = {"fieldId": "1687", "fieldName": "品牌",
                 "valueId": "596120136", "valueName": "无品牌"}
    try:
        with engine.begin() as conn:
            conn.execute(text("""INSERT INTO products(product_id,source_platform,title,title_status,uu_json)
                VALUES (:id,'douyin','品牌隔离测试','采集完成',CAST(:package AS jsonb))"""),
                {"id": product_id, "package": json.dumps(package, ensure_ascii=False)})
        repo = ProductRepository(engine)
        assert repo.set_default_brand(product_id, selection, force=True, mark_modified=False) == "updated"
        with engine.connect() as conn:
            saved, status, queue_state = conn.execute(text("""SELECT uu_json,title_status,
                (SELECT state FROM product_prechecks WHERE product_id=:id) FROM products WHERE product_id=:id"""),
                {"id": product_id}).one()
        assert saved["category_properties_value"]["value"]["1687"] == [{
            "diy_type": 0, "k": "品牌", "value_id": "596120136", "value_name": "无品牌",
        }]
        assert saved["category_properties_value"]["value"]["100"] == package["category_properties_value"]["value"]["100"]
        assert saved["unrelated"] == package["unrelated"] and status == "采集完成" and queue_state == "pending"
        assert repo.set_default_brand(product_id, selection, force=True, mark_modified=False) == "already"
        with engine.begin() as conn:
            conn.execute(text("""UPDATE products SET title_status='采集完成 | 商品库已修改',
                uu_json=jsonb_set(uu_json,'{category_properties_value,value,1687}',
                '[{"k":"品牌","value_id":"2065951823","value_name":"HP/惠普"}]'::jsonb)
                WHERE product_id=:id"""), {"id": product_id})
        assert repo.set_default_brand(product_id, selection, force=False, mark_modified=False) == "manual"
        with engine.connect() as conn:
            assert conn.execute(text("""SELECT uu_json #>> '{category_properties_value,value,1687,0,value_name}'
                FROM products WHERE product_id=:id"""), {"id": product_id}).scalar_one() == "HP/惠普"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_worker_brand_write_is_fenced_by_precheck_claim(engine):
    from uuid import uuid4
    from app.modules.prechecks.queue import PrecheckQueue

    product_id = str(uuid4().int)[:19]
    package = {"goodsInfo": {"goodsName": "隔离品牌测试", "catId4": "1000008074"},
               "category_properties_value": {"value": {}}}
    selection = {"fieldId": "1687", "fieldName": "品牌", "valueId": "596120136", "valueName": "无品牌"}
    repo, queue = ProductRepository(engine), PrecheckQueue(engine)
    try:
        with engine.begin() as conn:
            conn.execute(text("""INSERT INTO products(product_id,source_platform,title,title_status,uu_json)
                VALUES (:id,'douyin','隔离品牌测试','采集完成',CAST(:package AS jsonb))"""),
                {"id": product_id, "package": json.dumps(package, ensure_ascii=False)})
        old = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        queue.enqueue([product_id])
        current = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        assert repo.set_default_brand(product_id, selection, expected_precheck_claim=old) == "stale"
        with engine.connect() as conn:
            assert conn.execute(text("SELECT uu_json FROM products WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == package
        assert repo.set_default_brand(product_id, selection, expected_precheck_claim=current) == "updated"
        result = queue.results([product_id])[0]
        assert result["revision"] == current["revision"] + 1 and result["state"] == "pending"
        assert queue.complete(current, {"status": "ready", "issues": []}) is False
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_worker_brand_waits_for_concurrent_edit_then_rejects_stale_claim(engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from uuid import uuid4
    from app.modules.prechecks.queue import PrecheckQueue

    product_id = str(uuid4().int)[:19]
    package = {"goodsInfo": {"goodsName": "隔离编辑测试", "catId4": "1000008074"},
               "category_properties_value": {"value": {}}}
    edited = {"goodsInfo": package["goodsInfo"], "category_properties_value": {"value": {
        "1687": [{"k": "品牌", "value_id": "manual", "value_name": "手动品牌"}]}}}
    selection = {"fieldId": "1687", "fieldName": "品牌", "valueId": "596120136", "valueName": "无品牌"}
    repo, queue = ProductRepository(engine), PrecheckQueue(engine)
    locked, release, started = Event(), Event(), Event()
    try:
        with engine.begin() as conn:
            conn.execute(text("""INSERT INTO products(product_id,source_platform,title,title_status,uu_json)
                VALUES (:id,'douyin','隔离编辑测试','采集完成',CAST(:package AS jsonb))"""),
                {"id": product_id, "package": json.dumps(package, ensure_ascii=False)})
        claim = next(item for item in queue.claim(100) if item["product_id"] == product_id)

        def edit():
            with engine.begin() as conn:
                conn.execute(text("SELECT product_id FROM products WHERE product_id=:id FOR UPDATE"), {"id": product_id})
                locked.set()
                assert release.wait(10)
                conn.execute(text("""UPDATE products SET uu_json=CAST(:package AS jsonb),
                    title_status='商品库已修改' WHERE product_id=:id"""),
                    {"id": product_id, "package": json.dumps(edited, ensure_ascii=False)})

        def brand():
            started.set()
            return repo.set_default_brand(product_id, selection, expected_precheck_claim=claim)

        with ThreadPoolExecutor(max_workers=2) as pool:
            editing = pool.submit(edit)
            assert locked.wait(10)
            applying = pool.submit(brand)
            try:
                assert started.wait(10)
                assert not applying.done()
            finally:
                release.set()
            editing.result(timeout=15)
            assert applying.result(timeout=15) == "stale"
        with engine.connect() as conn:
            assert conn.execute(text("SELECT uu_json FROM products WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == edited
        assert queue.complete(claim, {"status": "ready", "issues": []}) is False
    finally:
        release.set()
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_direct_worker_result_uses_real_queue_and_preserves_new_revision(engine, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.main import create_application
    from app.modules.prechecks import worker_delivery
    from app.modules.prechecks.queue import PrecheckQueue

    task_id, device_id = uuid4(), uuid4()
    product_id = "12345678"
    queue = PrecheckQueue(engine)
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id, source_platform, source_product_id, title,
            shop_name, category_path, current_price_min, current_price_max, captured_at, title_status, uu_json)
            VALUES (:id, 'douyin', :id, '测试商品', '测试店', '家居/厨房', 9.9, 9.9,
                    now(), '商品库已修改', '{"goodsInfo":{"catId1":"100","catId2":"200","catId3":"300"}}')"""),
            {"id": product_id})
        conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
            VALUES (:id,'main',0,'','https://fixture.invalid/main.png')"""), {"id": product_id})
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
            VALUES (:id,'sku-1','白色',9.9,0)"""), {"id": product_id})
    try:
        revision = queue.results([product_id])[0]["revision"]
        original_claim = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        context = SimpleNamespace(task_id=task_id, device_id=device_id, product_id=product_id,
                                  revision=revision, category_id="300", local_shop_id="local", platform_shop_id="shop")
        settings = Settings(_env_file=None, auto_precheck_enabled=True, worker_precheck_enabled=True)

        class Central:
            def __init__(self, settings):
                pass
            def worker_delivery_context(self, actual_task, actual_device, token):
                assert (actual_task, actual_device, token) == (task_id, device_id, "ccw_test")
                return context

        monkeypatch.setattr(worker_delivery, "get_settings", lambda: settings)
        monkeypatch.setattr(worker_delivery, "get_database_engine", lambda: engine)
        monkeypatch.setattr(worker_delivery, "CentralApplicationClient", Central)
        body = {"status": "success", "error_code": None, "error_message": None,
                "result": {"kind": "douyin.category_schema", "category_id": "300", "device_id": str(device_id),
                           "local_shop_id": "local", "platform_shop_id": "shop", "http_status": 200,
                           "platform_code": 0, "items": []}}
        wire = json.dumps(body, separators=(",", ":")).encode()
        headers = {"Authorization": "Bearer ccw_test", "X-Device-ID": str(device_id)}
        with TestClient(create_application()) as client:
            first = client.post(f"/api/v1/worker-precheck-results/{task_id}", content=wire, headers=headers)
            assert first.status_code == 200 and first.json()["accepted"] is True
            assert not queue.wait_for_worker(original_claim)  # a fast Worker already finished this claim
            saved = queue.results([product_id])[0]
            assert saved["state"] == "done" and saved["result"]["status"] == "ready"
            assert "_worker_receipt" not in saved["result"]
            repeated = client.post(f"/api/v1/worker-precheck-results/{task_id}", content=wire, headers=headers)
            assert repeated.status_code == 200 and repeated.json()["accepted"] is True
            changed = dict(body, result={**body["result"], "items": [{"id": "different"}]})
            conflict = client.post(f"/api/v1/worker-precheck-results/{task_id}",
                                   content=json.dumps(changed).encode(), headers=headers)
            assert conflict.status_code == 409
            assert queue.results([product_id])[0]["result"] == saved["result"]
            assert queue.enqueue([product_id])[0]["revision"] > revision
            stale = client.post(f"/api/v1/worker-precheck-results/{task_id}", content=wire, headers=headers)
            assert stale.status_code == 200 and stale.json()["accepted"] is False
            assert queue.results([product_id])[0]["state"] == "pending"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


@pytest.mark.parametrize("native", [False, True])
def test_product_owned_precheck_uses_real_queue_and_fences_revision(engine, monkeypatch, tmp_path, native):
    """Direct claim and delivery use real PostgreSQL, with only the center simulated."""
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.main import create_application
    from app.modules.central.client import CentralDeviceShop, CentralPrecheckExecutorShop
    from app.modules.prechecks import direct_api
    from app.modules.prechecks.direct_client import DirectPrecheckClient
    from app.modules.prechecks.queue import PrecheckQueue

    product_id = "32345678"
    device_id, shop_id, instance_id = uuid4(), uuid4(), uuid4()
    token = "ccw_" + "x" * 64
    settings = Settings(_env_file=None, auto_precheck_enabled=True, worker_precheck_enabled=not native,
                        direct_worker_precheck_enabled=not native, native_workstation_precheck_enabled=native,
                        direct_workstation_precheck_devices=str(device_id) if native else "",
                        direct_workstation_legacy_queue_drained=native, category_cache_file=tmp_path / "cache.sqlite3")
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id,source_platform,source_product_id,title,
            shop_name,category_path,current_price_min,current_price_max,captured_at,title_status,uu_json)
            VALUES (:id,'douyin',:id,'测试商品','测试店','家居/厨房',9.9,9.9,now(),
                    '商品库已修改','{\"goodsInfo\":{\"catId1\":\"100\",\"catId2\":\"200\",\"catId3\":\"300\"}}')"""),
            {"id": product_id})
        conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
            VALUES (:id,'main',0,'','https://fixture.invalid/main.png')"""), {"id": product_id})
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
            VALUES (:id,'sku-1','白色',9.9,0)"""), {"id": product_id})
    try:
        queue = PrecheckQueue(engine)
        revision = queue.results([product_id])[0]["revision"]
        original = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        dispatch = DirectPrecheckClient(settings)
        ticket = dispatch.submit_worker_precheck(original, "300", "测试商品", delivery="product",
                                                  require_schema_metadata=True)
        assert dispatch.submit_worker_precheck(original, "300", "测试商品", delivery="product",
                                               require_schema_metadata=True).task_id == ticket.task_id
        assert queue.wait_for_worker(original)

        calls = []
        class Central:
            def __init__(self, _): pass
            def authenticate_worker(self, actual, credential):
                assert not native
                assert (actual, credential) == (device_id, token)
                calls.append("authenticate")
            def authenticate_workstation(self, actual, credential):
                assert native and (actual, credential) == (device_id, token)
                calls.append("authenticate")
            def legacy_prechecks_inflight(self):
                assert not native
                calls.append("legacy")
                return 0
            def list_device_shops(self):
                assert not native
                calls.append("directory")
                return [CentralDeviceShop(device_id=device_id, local_shop_id="local", platform_shop_id="shop",
                    shop_id=shop_id, display_name="fixture", platform="douyin", session_status="valid",
                    session_revision="a" * 64, worker_version="0.5.27", capability_version="2.0.3")]
            def list_precheck_executor_shops(self, actual, kind):
                assert native and (actual, kind) == (device_id, "workstation")
                calls.append("directory")
                return [CentralPrecheckExecutorShop(device_id=device_id, local_shop_id="local", platform_shop_id="shop",
                    shop_id=shop_id, display_name="fixture", platform="douyin", session_status="valid",
                    session_revision="a" * 64, executor_kind="workstation", executor_version="0.6.0-dev.109",
                    capability_version="2.0.3", instance_id=instance_id, generation=1)]

        monkeypatch.setattr(direct_api, "get_settings", lambda: settings)
        monkeypatch.setattr(direct_api, "get_database_engine", lambda: engine)
        monkeypatch.setattr(direct_api, "CentralApplicationClient", Central)
        client = TestClient(create_application())
        headers = {"Authorization": "Bearer " + token, "X-Device-ID": str(device_id)}
        if native:
            headers.update({"X-Precheck-Instance": str(instance_id), "X-Precheck-Generation": "1"})
        prefix = "/api/v1/direct-precheck-workstation" if native else "/api/v1/direct-precheck-worker"
        claim = client.post(prefix + "/claim", headers=headers)
        assert claim.status_code == 200 and claim.json()["task_id"] == str(ticket.task_id)
        headers["X-Precheck-Attempt"] = str(claim.json()["direct_attempt"])
        calls.clear()
        terminal = {"status": "success", "error_code": None, "error_message": None,
                    "result": {"kind": "douyin.category_schema", "category_id": "300",
                               "device_id": str(device_id), "local_shop_id": "local", "platform_shop_id": "shop",
                               "http_status": 200, "platform_code": 0, "items": []}}
        wire = json.dumps(terminal, separators=(",", ":")).encode()
        path = f"{prefix}/{ticket.task_id}/result"
        first = client.post(path, headers=headers, content=wire)
        assert first.status_code == 200 and first.json()["accepted"] is True
        saved = queue.results([product_id])[0]
        assert saved["revision"] == revision and saved["state"] == "done"
        assert client.post(path, headers=headers, content=wire).json()["accepted"] is True
        assert calls == []
        assert queue.enqueue([product_id])[0]["revision"] > revision
        stale = client.post(path, headers=headers, content=wire)
        assert stale.status_code == 200
        assert queue.results([product_id])[0]["state"] == "pending"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_expired_shop_defers_real_queue_then_another_shop_completes(engine, monkeypatch):
    """Product API and PostgreSQL are real; central/Worker responses are synthetic."""
    import hashlib
    from types import SimpleNamespace
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.main import create_application
    from app.modules.prechecks import worker_delivery
    from app.modules.prechecks.queue import PrecheckQueue

    product_id = "22345678"
    task_a, task_b, device_id = uuid4(), uuid4(), uuid4()
    queue = PrecheckQueue(engine)
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id,source_platform,source_product_id,title,
            shop_name,category_path,current_price_min,current_price_max,captured_at,title_status,uu_json)
            VALUES (:id,'douyin',:id,'测试商品','测试店','家居/厨房',9.9,9.9,now(),
                    '商品库已修改','{\"goodsInfo\":{\"catId1\":\"100\",\"catId2\":\"200\",\"catId3\":\"300\"}}')"""),
            {"id": product_id})
        conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
            VALUES (:id,'main',0,'','https://fixture.invalid/main.png')"""), {"id": product_id})
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
            VALUES (:id,'sku-1','白色',9.9,0)"""), {"id": product_id})
    try:
        revision = queue.results([product_id])[0]["revision"]
        first_claim = next(item for item in queue.claim(100) if item["product_id"] == product_id)
        contexts = {task: SimpleNamespace(task_id=task, device_id=device_id, product_id=product_id,
            revision=revision, category_id="300", local_shop_id=local, platform_shop_id=shop,
            session_retry_supported=True, superseded=False)
            for task, local, shop in [(task_a, "local-a", "shop-a"), (task_b, "local-b", "shop-b")]}
        settings = Settings(_env_file=None, auto_precheck_enabled=True, worker_precheck_enabled=True)

        class Central:
            def __init__(self, settings):
                pass
            def worker_delivery_context(self, actual_task, actual_device, token):
                assert actual_device == device_id and token == "ccw_test"
                return contexts[actual_task]

        monkeypatch.setattr(worker_delivery, "get_settings", lambda: settings)
        monkeypatch.setattr(worker_delivery, "get_database_engine", lambda: engine)
        monkeypatch.setattr(worker_delivery, "CentralApplicationClient", Central)
        def payload(local, shop, *, expired):
            result = {"kind": "douyin.category_schema", "category_id": "300", "device_id": str(device_id),
                      "local_shop_id": local, "platform_shop_id": shop}
            result.update({"error_stage": "session", "safe_error_code": "SHOP_SESSION_EXPIRED"} if expired
                          else {"http_status": 200, "platform_code": 0, "items": []})
            return {"status": "failed" if expired else "success", "result": result,
                    "error_code": "SHOP_SESSION_EXPIRED" if expired else None, "error_message": None}
        expired_wire = json.dumps(payload("local-a", "shop-a", expired=True), separators=(",", ":")).encode()
        success_wire = json.dumps(payload("local-b", "shop-b", expired=False), separators=(",", ":")).encode()
        headers = {"Authorization": "Bearer ccw_test", "X-Device-ID": str(device_id)}
        with TestClient(create_application()) as client:
            first = client.post(f"/api/v1/worker-precheck-results/{task_a}", content=expired_wire, headers=headers)
            assert first.status_code == 200 and first.json()["accepted"] is True
            assert not queue.wait_for_worker(first_claim)
            assert queue.results([product_id])[0]["state"] == "pending"
            # Simulate the existing five-second queue delay without waiting.
            with engine.begin() as conn:
                conn.execute(text("UPDATE product_prechecks SET available_at=now() WHERE product_id=:id"),
                             {"id": product_id})
            next_claim = next(item for item in queue.claim(100) if item["product_id"] == product_id)
            assert next_claim["revision"] == revision
            contexts[task_a].superseded = True
            contexts[task_a].receipt_sha256 = hashlib.sha256(expired_wire).hexdigest()
            replay = client.post(f"/api/v1/worker-precheck-results/{task_a}", content=expired_wire, headers=headers)
            assert replay.status_code == 200 and replay.json()["accepted"] is True
            assert queue.results([product_id])[0]["state"] == "running"
            completed = client.post(f"/api/v1/worker-precheck-results/{task_b}", content=success_wire, headers=headers)
            assert completed.status_code == 200 and completed.json()["accepted"] is True
            result = queue.results([product_id])[0]
            assert result["state"] == "done" and result["result"]["status"] == "ready"
            assert client.post(f"/api/v1/worker-precheck-results/{task_a}", content=expired_wire,
                               headers=headers).status_code == 200
            assert queue.results([product_id])[0]["result"] == result["result"]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_platform_retry_survives_restart_and_old_receipt_cannot_overwrite(engine, monkeypatch, tmp_path):
    """Real product queue and private SQLite; central and Worker are synthetic."""
    import hashlib
    from types import SimpleNamespace
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.main import create_application
    from app.modules.prechecks import worker_delivery
    from app.modules.prechecks.queue import PrecheckQueue
    from app.modules.prechecks.runner import PrecheckRunner

    product_id = '22345679'
    task_a, task_b, device_id = uuid4(), uuid4(), uuid4()
    queue = PrecheckQueue(engine)
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO products(product_id,source_platform,source_product_id,title,
            shop_name,category_path,current_price_min,current_price_max,captured_at,title_status,uu_json)
            VALUES (:id,'douyin',:id,'测试商品','测试店','家居/厨房',9.9,9.9,now(),
                    '商品库已修改','{\"goodsInfo\":{\"catId1\":\"100\",\"catId2\":\"200\",\"catId3\":\"300\"}}')"""),
            {'id': product_id})
        conn.execute(text("""INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url)
            VALUES (:id,'main',0,'','https://fixture.invalid/main.png')"""), {'id': product_id})
        conn.execute(text("""INSERT INTO product_skus(product_id,sku_id,sku_name,current_price,sort_order)
            VALUES (:id,'sku-1','白色',9.9,0)"""), {'id': product_id})
    try:
        revision = queue.results([product_id])[0]['revision']
        next(item for item in queue.claim(100) if item['product_id'] == product_id)
        contexts = {task: SimpleNamespace(task_id=task, device_id=device_id, product_id=product_id,
            revision=revision, category_id='300', local_shop_id=local, platform_shop_id=shop,
            session_retry_supported=True, platform_retry_supported=True, superseded=False)
            for task, local, shop in [(task_a, 'local-a', 'shop-a'), (task_b, 'local-b', 'shop-b')]}
        settings = Settings(_env_file=None, auto_precheck_enabled=True, worker_precheck_enabled=True,
                            category_cache_file=tmp_path / 'category.sqlite3')
        submissions = []
        class Central:
            def __init__(self, settings): pass
            def worker_delivery_context(self, actual_task, actual_device, token):
                assert actual_device == device_id and token == 'ccw_test'
                return contexts[actual_task]
            def submit_worker_precheck(self, claim, category, title, **options):
                submissions.append(options)
                return SimpleNamespace(task_id=task_a if len(submissions) == 1 else task_b)

        central = Central(settings)
        runner = PrecheckRunner(engine, settings)
        runner.central = central
        monkeypatch.setattr(worker_delivery, 'get_settings', lambda: settings)
        monkeypatch.setattr(worker_delivery, 'get_database_engine', lambda: engine)
        monkeypatch.setattr(worker_delivery, 'CentralApplicationClient', lambda _: central)
        monkeypatch.setattr(worker_delivery, 'PrecheckRunner', lambda *_: runner)
        def result(local, shop):
            return {'kind': 'douyin.category_schema', 'category_id': '300', 'device_id': str(device_id),
                    'local_shop_id': local, 'platform_shop_id': shop, 'http_status': 200}
        failed = {'status': 'failed', 'result': {**result('local-a', 'shop-a'), 'platform_code': 10004,
                  'error_stage': 'platform', 'safe_error_code': 'PLATFORM_BUSINESS_REJECTED'},
                  'error_code': 'PLATFORM_BUSINESS_REJECTED', 'error_message': 'safe'}
        succeeded = {'status': 'success', 'result': {**result('local-b', 'shop-b'), 'platform_code': 0, 'items': []},
                     'error_code': None, 'error_message': None}
        failed_wire = json.dumps(failed, ensure_ascii=False, indent=2).encode()
        success_wire = json.dumps(succeeded, separators=(',', ':')).encode()
        headers = {'Authorization': 'Bearer ccw_test', 'X-Device-ID': str(device_id)}
        with TestClient(create_application()) as client:
            response = client.post(f'/api/v1/worker-precheck-results/{task_a}', content=failed_wire, headers=headers)
            assert response.status_code == 200 and response.json()['accepted'] is True
            assert queue.results([product_id])[0]['state'] == 'pending'
            assert runner.retry_store.latest(product_id, revision).body == failed_wire

            # A new runner represents a process restart; the exact proof survives.
            runner = PrecheckRunner(engine, settings)
            runner.central = central
            for expected in ('pending', 'running'):
                with engine.begin() as conn:
                    conn.execute(text('UPDATE product_prechecks SET available_at=now() WHERE product_id=:id'), {'id': product_id})
                claim = next(item for item in queue.claim(100) if item['product_id'] == product_id)
                runner.process(claim)
                assert queue.results([product_id])[0]['state'] == expected
            assert submissions[0]['retry']['terminal_json'].encode() == failed_wire
            assert submissions[1]['retry']['terminal_json'].encode() == failed_wire
            assert runner.retry_store.latest(product_id, revision).dispatched

            contexts[task_a].superseded = True
            contexts[task_a].receipt_sha256 = hashlib.sha256(failed_wire).hexdigest()
            assert client.post(f'/api/v1/worker-precheck-results/{task_a}', content=failed_wire, headers=headers).status_code == 200
            assert queue.results([product_id])[0]['state'] == 'running'
            assert client.post(f'/api/v1/worker-precheck-results/{task_b}', content=success_wire, headers=headers).status_code == 200
            final = queue.results([product_id])[0]
            assert final['state'] == 'done' and final['result']['status'] == 'ready'
            assert runner.retry_store.latest(product_id, revision) is None
            assert client.post(f'/api/v1/worker-precheck-results/{task_a}', content=failed_wire, headers=headers).status_code == 200
            assert queue.results([product_id])[0]['result'] == final['result']
    finally:
        with engine.begin() as conn:
            conn.execute(text('DELETE FROM products WHERE product_id=:id'), {'id': product_id})


def test_one_time_owned_image_migration_is_atomic_and_idempotent(engine):
    import hashlib
    from app.modules.product_images.migrate_urls import migrate

    old = "https://migration-old.example.test"
    public = "https://migration-current.example.test"
    owned = old + "/rpa/v1/product-images/" + "a" * 32 + ".png"
    cdn = "https://source.example.test/rpa/v1/product-images/" + "b" * 32 + ".png"
    repo = ProductRepository(engine)
    product_id = repo.create_manual("图片迁移隔离商品")
    try:
        with engine.begin() as conn:
            package = conn.execute(text("SELECT uu_json FROM products WHERE product_id=:id"), {"id": product_id}).scalar_one()
            package["goodsInfo"]["goodsImageList"] = [owned, cdn]
            conn.execute(text("UPDATE products SET uu_json=CAST(:package AS jsonb) WHERE product_id=:id"),
                         {"package": json.dumps(package, ensure_ascii=False), "id": product_id})
            conn.execute(text("INSERT INTO product_images(product_id,image_type,sort_order,rel_path,source_url) "
                              "VALUES (:id,'main',0,'',:url)"), {"id": product_id, "url": owned})
        report = migrate(engine, public, [old])
        assert report == {"products": 1, "image_rows": 1, "sku_rows": 0, "applied": False}
        with engine.connect() as conn:
            assert conn.execute(text("SELECT source_url FROM product_images WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == owned
        assert migrate(engine, public, [old], apply=True) == {
            "products": 1, "image_rows": 1, "sku_rows": 0, "applied": True}
        with engine.connect() as conn:
            row = conn.execute(text("SELECT uu_json::text,uu_sha256 FROM products WHERE product_id=:id"),
                               {"id": product_id}).one()
            values = json.loads(row[0])["goodsInfo"]["goodsImageList"]
            assert values == [public + "/rpa/v1/product-images/" + "a" * 32 + ".png", cdn]
            assert row[1] == hashlib.sha256(row[0].encode("utf-8")).hexdigest()
            assert conn.execute(text("SELECT source_url FROM product_images WHERE product_id=:id"),
                                {"id": product_id}).scalar_one() == values[0]
        assert migrate(engine, public, [old], apply=True)["products"] == 0
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:id"), {"id": product_id})


def test_listing_closure_guarded_moves(engine, tmp_path):
    from test_listing_closure_postgres import test_guarded_move_and_recovery_preserve_manual_or_changed_products
    test_guarded_move_and_recovery_preserve_manual_or_changed_products(engine, tmp_path)


def test_listing_closure_committed_move_recovery(engine, tmp_path):
    from test_listing_closure_postgres import test_old_move_never_restarts_after_process_restart
    test_old_move_never_restarts_after_process_restart(engine, tmp_path)


def test_shared_ledger_product_claim_handoff_and_retry(engine, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.core.security.access import require_api_access
    from app.core.security.scoped_tokens import Principal
    from app.main import create_application
    from app.modules.ai_workflow import api, ledger, service
    from app.modules.ai_workflow.store import WorkflowStore

    settings = Settings(_env_file=None, enable_group_writes=True, enable_product_writes=True,
                        ai_workflow_file=tmp_path / "test.sqlite3", ai_ledger_token_file=tmp_path / "test-key")
    repo = ProductRepository(engine)
    products = ProductService(repo, settings)
    groups = [str(products.save_group(name + uuid4().hex[:8])["group"]["groupId"])
              for name in ("自由建组", "待上架")]
    product = repo.create_manual("商品任务模拟", group_id=groups[0])
    store = WorkflowStore(settings.ai_workflow_file, reporting_enabled=True, ledger_source="pdc")
    workflow = service.WorkflowService(engine, store)
    perms = frozenset({"product.read", "product.update", "group.assign"})
    actors = [Principal(str(i), perms, frozenset(groups)) for i in range(6)]
    rule = dict(kind="pl_" + uuid4().hex, version=1, steps=["work", "verify"], outcomes=["verified"])
    other = dict(rule, kind="pl_" + uuid4().hex)
    path = "/api/v1/ai-workflow"
    clock = service.now()
    monkeypatch.setattr(service, "now", lambda: clock)
    monkeypatch.setattr("app.core.security.access.get_settings", lambda: settings)
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "_service", lambda: workflow)
    def remote(config, method, url, **data):
        assert config == settings
        if url == "/types":
            if method == "GET":
                return {"items": [rule, other], "source": "pdc"}
            assert data["json"]["actorRef"] == ledger.digest(principal.token_id)
            return rule
        assert url == "" and data["params"]["objectId"] == product
        return {"items": [dict(origin="product-ai", source="pdc", objectId=product)]}

    monkeypatch.setattr(ledger, "remote", remote)
    def acquire(who):
        try:
            return workflow.claim(product, groups[0], str(uuid4()), who, rule=rule)
        except service.WorkflowError as exc:
            assert exc.status == 409
    try:
        with ThreadPoolExecutor(max_workers=len(actors)) as pool:
            replies = list(pool.map(acquire, actors))
        first, = filter(None, replies)
        principal = actors[replies.index(first)]
        app = create_application()
        app.dependency_overrides[require_api_access] = lambda: principal
        with TestClient(app) as c:
            def post(endpoint, body, status=200):
                r = c.post(path + "/" + endpoint, json=body)
                assert r.status_code == status
                return r.json()

            definition = dict(label="改图", completion="核对保存的图片", eventId=uuid4().hex)
            assert post("types", definition)["kind"] == rule["kind"]
            post("types", dict(definition, actorRef="fake"), 422)
            one = dict(productId=product, attemptId=first["attemptId"])
            task = first["taskId"]
            with engine.begin() as conn:
                conn.execute(text("UPDATE products SET group_id=CAST(:g AS uuid) WHERE product_id=:p"),
                             {"g": groups[1], "p": product})
            owner = principal
            principal = Principal(owner.token_id, perms, frozenset({groups[0]}))
            post("heartbeat", one, 404)
            assert c.get(path + "/ledger", params={"productId": product}).status_code == 404
            post("claim", dict(one, kind=rule["kind"]), 404)
            principal = owner
            assert c.get(path + "/ledger", params={"productId": product}).json()["currentGroupId"] == groups[1]
            # Same attempt after a lost reply does not require a live catalog.
            monkeypatch.setattr(ledger, "remote", lambda *a, **kw: pytest.fail("unexpected call"))
            assert post("claim", dict(one, groupId=groups[0], kind=rule["kind"]))["taskId"] == task
            assert post("heartbeat", dict(one, step="verify"))["stageGroupId"] == groups[1]
            post("heartbeat", dict(one, step="work"), 409)
            post("result", dict(one, outcome="completed", expectedVersion="0"*64), 409)
            paused = dict(one, outcome="paused", reason="连接超时", reasonCode="network")
            assert post("result", paused)["taskId"] == post("result", paused)["taskId"] == task
            post("result", dict(paused, reason="另一个结果"), 409)
            two = dict(one, attemptId=str(uuid4()))
            principal = actors[(actors.index(owner)+1) % len(actors)]
            assert post("claim", dict(two, kind=rule["kind"]))["taskId"] == task
            clock += service.LEASE + timedelta(seconds=1)
            three = dict(two, attemptId=str(uuid4()))
            assert post("claim", dict(three, kind=rule["kind"]))["taskId"] == task
            post("result", dict(two, outcome="failed", reason="迟到"), 409)
            completed = dict(three, outcome="completed", expectedVersion=first["version"])
            post("result", dict(completed, decision="invalid"), 422)
            assert post("result", completed)["taskId"] == post("result", completed)["taskId"] == task
            monkeypatch.setattr(ledger, "remote", remote)
            four = dict(three, attemptId=str(uuid4()))
            post("claim", dict(four, kind=rule["kind"]), 409)
            post("claim", dict(four, kind="listing"), 422)
            task2 = post("claim", dict(four, kind=other["kind"]))["taskId"]
            assert task2 != task
            replay = post("result", completed)
            assert replay["taskId"] == task and replay["status"] == "completed" and not replay["leaseUntil"]
            assert post("query", {"productIds": [product]})["items"][0]["status"] == "running"
            post("result", dict(four, outcome="failed", reason="素材不完整"))
            rework = dict(productId=product, kind=rule["kind"], previousTaskId=task, attemptId=str(uuid4()))
            task3 = post("claim", rework)["taskId"]
            assert len({task, task2, task3}) == 3
            result = dict(productId=product, attemptId=rework["attemptId"], expectedVersion=first["version"],
                          outcome="completed", nextGroupId=groups[0])
            assert post("result", result)["taskId"] == post("result", result)["taskId"] == task3
            post("claim", dict(rework, attemptId=str(uuid4())), 409)
            data = post("query", {"productIds": [product]})["items"][0]
            assert data["stageGroupId"] == groups[1]
            assert {t["taskId"] for t in data["ledgerTasks"]} == {task2, task3}
        with store.transaction() as db:
            rows = [json.loads(r[0])["event"] for r in db.execute(
                "SELECT payload FROM workflow_reporting_outbox WHERE status='ledger' ORDER BY sequence")]
            assert [e["sequence"] for e in rows if e["taskId"] == task] == [1,2,3,4,5,6]
            assert len(rows) == 10
            assert all("actor" not in e and "reasonText" not in e for e in rows)
            assert db.execute("SELECT count(*) FROM workflow_reporting_outbox WHERE status='pending'").fetchone()[0]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:p"), {"p": product})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"),
                         {"ids": groups})


def test_cost_only_transfer_preserves_stock_and_cost_on_read_and_edit(engine):
    from uuid import uuid4
    from pydantic import ValidationError
    from app.modules.products.errors import ProductRequestError
    from app.modules.products.schemas import ManualProductCreate, ProductEdit
    from app.modules.prechecks.sku_rules import plan_sku_rules

    seed = uuid4().hex
    codes = {"sku-a": "10.00", "sku-b": "17.00"}
    ref = dict(candidateId=str(uuid4()), captureVersion="c"*64, draftHash="d"*64, costVersion=1, goodsCosts=codes)
    structure = dict(groups=[dict(sourceIndex=None, name="颜色",
                     values=[dict(id="local-"+k, name=k, url="") for k in codes])],
                     skus=[dict(sourceSpecIds=None, specIds=["local-"+k], stock="9", price="", merchantCode=k,
                                enabled=True) for k in codes])
    payload = dict(title="逐店测试", sourcePlatform="douyin", sourceProductId="4123456789123456789", draftSeed=seed,
                   transferRef=ref, edit=dict(title="逐店测试", expectedVersion="0"*64, specStructure=structure))
    with pytest.raises(ValidationError):
        ManualProductCreate.model_validate(dict(payload, transferRef={**ref, "goodsCosts": {"sku-a": "10.00"}}))
    body = ManualProductCreate.model_validate(payload)
    repo = ProductRepository(engine)
    pid = repo.create_manual(body.title, body.draftSeed, body.edit, source_product_id=body.sourceProductId,
                             transfer_ref=body.transferRef)
    detail = repo.detail(pid)
    snapshot = repo.edit_snapshot(pid)
    assert detail["transferRef"] == ref
    assert all(row["current_price"] is None for row in detail["skus"])
    assert {s["merchantCode"]:s["goodsCost"] for s in snapshot["skus"]} == codes
    rule = {"productSpecRule":{"supportPropertyDiy":True,"requiredSpecDetails":[
        dict(sellPropertyName="颜色",required=False,supportDiy=True,propertyValues=[])]}}
    plan = plan_sku_rules(snapshot, rule)
    assert not plan["issues"]
    assert all(not row["price"] and row["goodsCost"] == codes[row["merchantCode"]]
               for row in plan["snapshot"]["skus"])
    def change(**values):
        return repo.save_edit(pid,ProductEdit(expectedVersion=snapshot["version"],
                              skus=[dict(specIds=snapshot["skus"][0]["specIds"],**values)]))
    for invalid in [dict(price="99.00"),dict(merchantCode="sku-b")]:
        with pytest.raises(ProductRequestError):
            change(**invalid)
        assert repo.edit_snapshot(pid)["version"] == snapshot["version"]
    change(stock=13)
    updated = repo.edit_snapshot(pid)
    assert updated["skus"][0]["stock"] == 13
    assert updated["skus"][0]["goodsCost"]=="10.00" and not updated["skus"][0]["price"]

    # Append two SKUs to a real transferred package. Never populate a shared sale price.
    from copy import deepcopy
    from concurrent.futures import ThreadPoolExecutor
    from app.modules.products.errors import ProductEditConflict

    draft = deepcopy(structure)
    draft["groups"][0]["sourceIndex"] = 0
    for sku in draft["skus"]:
        sku["sourceSpecIds"] = sku["specIds"]
    draft["skus"][0]["stock"] = "13"
    for code, fee in (("single", "1.30"), ("free", "0")):
        draft["groups"][0]["values"].append(dict(id="local-"+code, name=code))
        draft["skus"].append(dict(specIds=["local-"+code], merchantCode=code, stock="8",
                                  goodsCost="4.4", shipping=fee, price="19.57"))
    def patch(value):
        return ProductEdit(expectedVersion=updated["version"], specStructure=value)

    for index, changes in [(0, dict(goodsCost="4.40")), (0, dict(shipping="0")),
                           (2, dict(merchantCode="sku-a")), (2, dict(merchantCode="")),
                           (2, dict(goodsCost=None)), (2, dict(shipping=None))]:
        invalid = deepcopy(draft)
        invalid["skus"][index].update(changes)
        with pytest.raises(ProductRequestError):
            repo.save_edit(pid, patch(invalid))
        assert repo.edit_snapshot(pid) == updated
    for key, invalid_amount in [("shipping", "-1"), ("goodsCost", "NaN"), ("goodsCost", "0.031")]:
        invalid = deepcopy(draft)
        invalid["skus"][2][key] = invalid_amount
        with pytest.raises(ValidationError):
            patch(invalid)

    def submit(_):
        try:
            repo.save_edit(pid, patch(draft))
            return True
        except ProductEditConflict:
            return False
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(submit, range(2))) == [False, True]
    after = repo.edit_snapshot(pid)
    assert after["skus"][:2] == updated["skus"]
    assert [(x["merchantCode"], x["goodsCost"], x["shipping"]) for x in after["skus"][2:]] == [
        ("single", "4.40", "1.30"), ("free", "4.40", "0.00")]
    detail = repo.detail(pid)
    assert len(detail["skus"]) == 4
    assert all(x["current_price"] is None for x in detail["skus"])
    assert detail["transferRef"] == {**ref, "goodsCosts": {**codes, "single":"4.40", "free":"4.40"},
                                      "addedShipping": {"single":"1.30", "free":"0.00"}}
    assert not plan_sku_rules(after, rule)["issues"]
    # Follow-up edits without cost fields preserve the values. Deleting added rows
    # removes only the corresponding additions, leaving the transfer untouched.
    for sku in draft["skus"][2:]:
        sku["sourceSpecIds"] = sku["specIds"]
        for key in ("price", "goodsCost", "shipping"):
            del sku[key]
    draft["groups"][0]["values"][-1]["name"] = "普通款"
    repo.save_edit(pid, ProductEdit(expectedVersion=after["version"], specStructure=draft))
    renamed = repo.edit_snapshot(pid)
    assert renamed["skus"] == after["skus"]
    repo.save_edit(pid, ProductEdit(expectedVersion=renamed["version"], skus=[
        dict(specIds=sku["specIds"], delete=True) for sku in renamed["skus"][2:]]))
    assert repo.detail(pid)["transferRef"] == ref
    assert repo.edit_snapshot(pid)["skus"] == updated["skus"]


def test_category_only_parallel_kinds_no_move_or_double_result(engine, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from uuid import uuid4
    from app.core.security.scoped_tokens import Principal
    from app.modules.ai_workflow import service
    from app.modules.ai_workflow.store import WorkflowConfig, WorkflowStore

    repo = ProductRepository(engine)
    products = ProductService(repo, Settings(_env_file=None, enable_group_writes=True, enable_product_writes=True))
    groups = [str(products.save_group(name + uuid4().hex[:8])["group"]["groupId"])
              for name in ("已上架", "厨房", "旧待人工")]
    product = repo.create_manual("多工序并行", group_id=groups[0])
    actors = [Principal(str(i), frozenset({"product.read", "product.update"}), frozenset(groups)) for i in range(8)]
    store = WorkflowStore(tmp_path / "work.db", reporting_enabled=True, ledger_source="pdc")
    store.save_config(WorkflowConfig(enabled=True, manualGroupId=groups[2], excludedGroupIds=[groups[0]]))
    workflow = service.WorkflowService(engine, store)
    rules = [dict(kind="pl_" + uuid4().hex, version=1, label=name, steps=["work", "verify"],
                  outcomes=["verified"]) for name in ("改图", "完善属性")]
    clock = service.now()
    monkeypatch.setattr(service, "now", lambda: clock)

    def claim(i):
        try:
            return workflow.claim(product, None, str(uuid4()), actors[i], rule=rules[i % 2], check_group=False)
        except service.WorkflowError as exc:
            assert exc.status == 409
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(claim, range(8)))
        a, b = [(actors[i], r) for i, r in enumerate(replies) if r]
        assert a[1]["kind"] != b[1]["kind"]
        assert workflow.query([product], actors[0])[0]["autoRoutingEnabled"] is False
        with engine.begin() as conn:
            conn.execute(text("UPDATE products SET group_id=CAST(:g AS uuid) WHERE product_id=:p"),
                         {"g": groups[1], "p": product})
        assert workflow.heartbeat(product, a[1]["attemptId"], a[0], "verify")["taskId"] == a[1]["taskId"]
        with pytest.raises(service.WorkflowError, match="其他"):
            workflow.heartbeat(product, a[1]["attemptId"], b[0])
        review = workflow.finish(product, b[1]["attemptId"], "review", "待核实", None, b[0])
        assert review["taskId"] == b[1]["taskId"]
        def done():
            return workflow.finish(product, a[1]["attemptId"], "completed", "", None, a[0], a[1]["version"])
        assert done()["taskId"] == done()["taskId"] == a[1]["taskId"]
        rule = next(r for r in rules if r["kind"] == b[1]["kind"])
        renewed = workflow.claim(product, None, str(uuid4()), actors[6], rule=rule, check_group=False)
        assert renewed["taskId"] == b[1]["taskId"]
        clock += service.LEASE + timedelta(seconds=1)
        assert {i["state"] for i in workflow.query([product], actors[0])[0]["ledgerTasks"]} == {"completed", "retry"}
        next_claim = workflow.claim(product, None, str(uuid4()), actors[7], rule=rule, check_group=False)
        workflow.finish(product, next_claim["attemptId"], "failed", "缺资料", None, actors[7])
        current = workflow.query([product], actors[0])[0]
        assert current["stageGroupId"] == groups[1] and current["participation"] == "active"
        assert {i["state"] for i in current["ledgerTasks"]} == {"completed", "failed"}
        assert {i["label"] for i in current["ledgerTasks"]} == {"改图", "完善属性"}
        assert next(i for i in current["ledgerTasks"] if i["state"] == "failed")["reason"] == "缺资料"
        assert current["history"][-1]["taskId"] == b[1]["taskId"]
        with store.transaction() as db:
            events = [json.loads(row[0])["event"] for row in db.execute(
                "SELECT payload FROM workflow_reporting_outbox WHERE status='ledger' ORDER BY sequence")]
        assert len({v["taskId"] for v in events}) == 2
        assert sum(v["state"] == "completed" for v in events) == 1
        assert [v["state"] for v in events if v["taskId"] == b[1]["taskId"]] == [
            "running", "review", "running", "running", "failed"]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=:p"), {"p": product})
            conn.execute(text("DELETE FROM product_groups WHERE group_id=ANY(CAST(:g AS uuid[]))"), {"g": groups})


def test_product_review_scoped_pagination_two_ai_handoff_and_automatic_precheck(engine, tmp_path, monkeypatch):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.core.security.access import require_api_access
    from app.core.security.scoped_tokens import MASTER, Principal
    from app.main import create_application
    from app.modules.ai_workflow import api, service
    from app.modules.ai_workflow.store import REVIEW_SQL, WorkflowStore
    from app.modules.products import api as product_api
    from app.modules.prechecks.ledger import PrecheckReceipts, materialize, _DEFINITION
    from app.modules.prechecks.queue import PrecheckQueue

    settings = Settings(_env_file=None, enable_group_writes=True, enable_product_writes=True,
                        ai_workflow_file=tmp_path / "review.sqlite3", ai_ledger_token_file=tmp_path / "test-key")
    repo = ProductRepository(engine)
    products = ProductService(repo, settings)
    groups = [str(products.save_group(name + uuid4().hex[:8])["group"]["groupId"]) for name in ("家居", "数码")]
    ids = [repo.create_manual("待确认模拟商品", group_id=groups[n]) for n in (0, 0, 1)]
    pid = ids[0]
    store = WorkflowStore(settings.ai_workflow_file, ledger_source="pdc")
    workflow = service.WorkflowService(engine, store)
    perms = frozenset({"product.read", "product.update", "group.read"})
    editor = Principal("editor", perms, frozenset({groups[0]}))
    other = Principal("other", perms, frozenset({groups[1]}))
    principal = editor
    kinds = [dict(kind="pl_" + uuid4().hex, version=1, label=label, steps=["work", "verify"],
                  outcomes=["verified"]) for label in ("补属性", "改图", "检查编码")]
    path = "/api/v1/ai-workflow"
    monkeypatch.setattr("app.core.security.access.get_settings", lambda: settings)
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(product_api, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "_service", lambda: workflow)
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: principal
    app.dependency_overrides[product_api.get_service] = lambda: products

    def review(identity, rule):
        attempt = str(uuid4())
        who = editor if identity != ids[2] else other
        claimed = workflow.claim(identity, None, attempt, who, rule=rule, check_group=False)
        reply = workflow.finish(identity, attempt, "review", "请核实" + rule["label"], None, who)
        assert claimed["taskId"] == reply["taskId"]
        return dict(productId=identity, taskId=reply["taskId"], sequence=reply["sequence"], answer="核对好了")

    try:
        assert not store.review_ids()
        targets = [review(pid, k) for k in kinds[:2]]
        review(ids[1], kinds[0])
        hidden = review(ids[2], kinds[0])
        live = workflow.claim(pid, None, str(uuid4()), editor, rule=kinds[2], check_group=False)
        with store.transaction() as db:
            assert "workflow_review_candidates" in str(db.execute("EXPLAIN QUERY PLAN " + REVIEW_SQL).fetchall())
        with TestClient(app) as client:
            def counts():
                response = client.get(path + "/review-counts")
                assert response.status_code == 200
                return response.json()
            def page(offset):
                response = client.get("/api/v1/products", params=dict(workflow="review", limit=1, offset=offset))
                assert response.status_code == 200
                return response.json()
            assert counts() == dict(ungrouped=0, review=2, byGroup={groups[0]: 2})
            assert page(0)["total"] == page(1)["total"] == 2
            assert {page(i)["items"][0]["product_id"] for i in range(2)} == set(ids[:2])
            assert client.post(path + "/resume", json=hidden).status_code == 404
            assert client.post(path + "/resume", json=dict(targets[0], answer=" ")).status_code == 422
            assert client.post(path + "/resume", json=dict(targets[0], sequence=9)).status_code == 409
            principal = Principal("reader", frozenset({"product.read"}), editor.groups)
            assert counts()["byGroup"] == {}
            assert client.post(path + "/resume", json=targets[0]).status_code == 403
            principal = editor
            with ThreadPoolExecutor(max_workers=4) as pool:
                replies = list(pool.map(lambda _: client.post(path + "/resume", json=targets[0]), range(4)))
            assert all(r.status_code == 200 for r in replies)
            assert client.post(path + "/resume", json=dict(targets[0], answer="不同意见")).status_code == 409
            assert counts()["review"] == 2
            assert client.post(path + "/resume", json=targets[1]).status_code == 200
            assert counts()["review"] == page(0)["total"] == 1
            assert workflow.location(pid, MASTER) == groups[0]
            assert workflow.heartbeat(pid, live["attemptId"], editor)["taskId"] == live["taskId"]
            resumed = workflow.claim(pid, None, str(uuid4()), editor, rule=kinds[0], check_group=False)
            assert resumed["taskId"] == targets[0]["taskId"]
            assert next(t for t in resumed["ledgerTasks"] if t["taskId"] == resumed["taskId"])["answer"] == "核对好了"
            with store.transaction() as db:
                events = [json.loads(r[0])["event"] for r in db.execute(
                    "SELECT payload FROM workflow_reporting_outbox WHERE status='ledger' ORDER BY sequence")]
            assert [e["state"] for e in events if e["taskId"] == resumed["taskId"]] == [
                "running", "review", "running", "retry", "running"]
            assert len({e["eventId"] for e in events}) == len(events)
            assert len({e["taskId"] for e in events}) == 5
            products.assign_group([ids[1]], groups[1])
            assert counts()["review"] == 0 and page(0)["items"] == []
            products.assign_group([ids[1]], groups[0])
            assert counts()["review"] == 1

        # A completed automatic check can never park or erase either active lease.
        queue = PrecheckQueue(engine, receipts=PrecheckReceipts(store))
        queue.enqueue([pid])
        claim = next(i for i in queue.claim(200) if i["product_id"] == pid)
        assert queue.complete(claim, {"status": "needs_completion", "issues": ["缺少品牌"]})
        assert not queue.complete(claim, {"status": "ready"})
        with store.transaction() as db:
            row, = db.execute("SELECT payload FROM workflow_reporting_outbox WHERE status='precheck'").fetchall()
            check = json.loads(row[0])["precheck"]
            auto = dict(_DEFINITION, kind="pl_" + uuid4().hex, version=1, automatic=True)
            materialize(store, db, check, auto)
            materialize(store, db, check, auto)
        view = workflow.query([pid], MASTER)[0]
        assert len(view["ledgerTasks"]) == 4
        auto_task, = [t for t in view["ledgerTasks"] if t.get("automatic")]
        assert auto_task["outcome"] == "needs_completion"
        assert workflow.heartbeat(pid, live["attemptId"], editor)["taskId"] == live["taskId"]
        assert workflow.heartbeat(pid, resumed["attemptId"], editor)["taskId"] == resumed["taskId"]
        assert workflow.location(pid, MASTER) == groups[0]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM products WHERE product_id=ANY(CAST(:ids AS text[]))"), {"ids": ids})
            conn.execute(text("DELETE FROM product_groups WHERE group_id::text=ANY(CAST(:ids AS text[]))"), {"ids": groups})
