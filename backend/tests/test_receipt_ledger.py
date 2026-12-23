"""New observations never apply closure history or dispatch. Network is entirely synthetic."""
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.modules.listing_closure import receipt_ledger as ledger
from app.modules.listing_closure.consumer import ClosureConsumer
from app.modules.listing_closure.service import ClosureService
from app.modules.listing_closure.store import ClosureStore

BASE = 'https://library.example'
NOW = 1800000000


def row(cursor, shop, **extra):
    execution = str(uuid4())
    item = dict(libraryBase=BASE, productId='manual:12345678', cursor=cursor, jstShopId=shop,
        executionId=execution, attemptId=execution, workerId=uuid4().hex, listingTaskId='',
        groupId=str(uuid4()), saleType=2, productVersion='a'*64, expectedVersion=None,
        status='vendor_success', vendorProductId='72727272'+shop, verifiedShopId=None,
        submittedAt='2027-01-15T08:00:00Z', observedAt='2027-01-15T08:00:10Z',
        platform=None, skuCount=1, skuLinks=[])
    item['receiptId']=hashlib.sha256('\0'.join((execution,BASE,shop,item['productId'])).encode()).hexdigest()
    return dict(item, **extra)


def test_receipt_roundtrip_failure_late_sku_isolation_and_restart(tmp_path,monkeypatch):
    now=NOW+120
    monkeypatch.setattr(ledger,'time',lambda:now)
    reader=tmp_path/'test-only'
    reader.write_text('synthetic-key')
    settings=Settings(_env_file=None, listing_closure_relay_base_url="https://relay.example",
        listing_closure_library_base_url=BASE, listing_closure_reader_token_file=reader, listing_ledger_enabled=True,
        listing_ledger_base_url="https://ops.example", listing_ledger_token_file=reader,
        listing_receipts_since=NOW-1,listing_receipts_after=701)
    old=row(702,'13',submittedAt='2020-01-01T00:00:00Z')
    a,b=row(703,'11'),row(704,'12',status='failed',vendorProductId='')
    ledger_rows,seen,logs={},{},[]
    missing=[True]
    unavailable=[True]
    def handler(req):
        q=req.url.params
        if req.url.host=='relay.example':
            assert req.method=='GET' and req.url.path.endswith('/trace/ledger')
            assert int(q['after'])>=701 and q['libraryBase']==BASE
            if q.get('receiptId') and unavailable:
                unavailable.pop()
                return httpx.Response(503)
            rows=[r for r in (old,a,b) if r['cursor']>int(q['after']) and
                  q.get('receiptId',r['receiptId'])==r['receiptId']]
            return httpx.Response(200,json={'items':rows,'more':False})
        assert req.url.host=='ops.example'
        if req.method=='GET':
            return httpx.Response(200,json={'items':[ledger_rows[q['taskId']]]})
        assert req.url.path.endswith('/listing-receipts')
        data=json.loads(req.content)
        assert data['shopId'] in ('11','12')
        task_id=seen.setdefault(data['receiptId'],str(uuid4()))
        state='failed' if data['status']=='failed' else 'completed'
        verified=bool(data['skuLinks'])
        item=dict(data,taskId=task_id,kind='listing',windowId=data['workerId'],sequence=3 if verified else 2,
                  platformShopId=data['verifiedShopId'],platformProductId=data['vendorProductId'],
                  outcome=data['goal'] if state=='completed' else None,state=state,
                  linkState='not_applicable' if state=='failed' else 'verified' if verified else 'pending')
        ledger_rows[task_id]=item
        if missing:
            missing.pop()
            raise httpx.ReadTimeout("lost after commit")
        return httpx.Response(200,json=item)

    def restart():
        store=ClosureStore(tmp_path/'closure.db')
        client=ClosureConsumer(ClosureService(None,store,BASE), settings, transport=httpx.MockTransport(handler))
        client.log_agent=SimpleNamespace(record=lambda *args,**kw:logs.append(kw['ledger_task_id']))
        assert not client.shadow.once()
        client.client.close()
        with store.transaction() as db:
            for table in ('closure_events','closure_attempts','closure_moves'):
                assert not db.execute('SELECT 1 FROM '+table).fetchone()
            return db.execute("SELECT count(*) FROM closure_cursors WHERE source LIKE '%:due:%'").fetchone()[0]
    assert restart()==1 and len(seen)==2 and len(logs)==1
    now+=61
    assert restart()==1 and len(logs)==1 and not unavailable
    now+=61
    assert restart()==1 and len(set(logs))==2
    a.update(verifiedShopId='100',platform=dict(platformShopId='100',platformProductId=a['vendorProductId'],
        platformState='offline',evidenceRef='independent.read',confirmedAt='2027-01-15T08:10:00Z'),
        skuLinks=[dict(librarySkuId='local-1',specIds=['red'],platformSkuId='991',evidenceRef='sku.read')])
    now+=901
    assert restart()==0 and restart()==0
    assert len(seen)==2 and len(logs)==3
    assert ledger_rows[seen[a['receiptId']]]['skuLinks']==[dict(librarySkuId='local-1',specIds=['red'],platformSkuId='991')]


def test_mismatched_trace_and_old_submissions_do_not_bind():
    a=row(1,'11')
    assert ledger.observation(a,'pdc',NOW+1) is None
    assert not ledger.observation(dict(a,expectedVersion='b'*64),'pdc',NOW-1)['versionMatched']
    for bad in (dict(a, productId='manual:99999999'),dict(a, saleType=-1),
                dict(a, jstShopId='21'),dict(a, submittedAt=None),
                dict(a, verifiedShopId='211', platform=dict(platformShopId='111',platformProductId=a['vendorProductId'],
                     platformState='offline',evidenceRef='product.read',confirmedAt='2027-01-15T08:10:00Z'))):
        with pytest.raises(ValueError):
            ledger.observation(bad,'pdc',NOW-1)
