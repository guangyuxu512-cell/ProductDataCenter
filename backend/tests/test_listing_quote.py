"""Store-specific quote resolution through the existing two service clients."""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from app.modules.listing_closure.consumer import ClosureConsumer
from app.modules.products.shop_quote import fetch_quote


@pytest.mark.parametrize("fault,status", [
    ("ok",200), ("unbound",409), ("wrong_shop",409), ("wrong_douyin",409),
    ("wrong_product",409), ("wrong_cost",409), ("duplicate",409), ("missing",409), ("timeout",503),
    ("added",200), ("wrong_shipping",409), ("wrong_qty",409), ("missing_new",409)
])
def test_shop_lookup_never_falls_back_to_another_store(tmp_path, fault, status):
    key = tmp_path / "sim"
    key.write_text("test",encoding="utf8")
    settings = SimpleNamespace(listing_ledger_enabled=True, listing_ledger_token_file=key,
        listing_closure_reader_token_file=key, listing_ledger_base_url="https://ops.test",
        listing_closure_relay_base_url="https://relay.test", listing_closure_library_base_url="https://pdc.test",
        listing_ledger_source="pdc")
    ref = dict(costVersion=1,candidateId="example",draftHash="a"*64,captureVersion="c"*64,goodsCosts={"X":"10.00"})
    if fault in {"added", "wrong_shipping", "wrong_qty", "missing_new"}:
        ref["goodsCosts"]["new"] = "4.40"
        ref["addedShipping"] = {"new":"0.00"}

    def handler(req):
        if req.url.host=="relay.test":
            assert req.method=="GET" and req.url.params["jstShopId"]=="121"
            assert req.url.path=="/listing-api/v1/trace/shop-bindings"
            return httpx.Response(200,json=dict(jstShopId="122" if fault=="wrong_shop" else "121",
                                                platformShopId=None if fault=="unbound" else "91121"))
        assert req.method=="POST" and req.url.path=="/api/v1/task-ledger/listing-quote"
        data=json.loads(req.content)
        assert data["jstShopId"]=="121" and data["platformShopId"]=="91121" and data["productId"]=="manual:1"
        if fault=="timeout":
            raise httpx.ReadTimeout("timeout")
        if fault=="missing":
            return httpx.Response(409)
        if fault=="wrong_product":
            data["productId"]="manual:2"
        if fault=="wrong_douyin":
            data["platformShopId"]="91122"
        rows=[dict(merchantCode="X",goodsCost="9.00" if fault=="wrong_cost" else "10.00",price="37.10")]
        if "addedShipping" in ref:
            assert data.pop("addedSkus") == {"new":{"goodsCost":"4.40", "shipping":"0.00"}}
            if fault != "missing_new":
                rows.append(dict(merchantCode="new", goodsCost="4.40", price="19.57",
                                 shipping="1.30" if fault=="wrong_shipping" else "0.00",
                                 quantity=2 if fault=="wrong_qty" else 1))
        else:
            assert "addedSkus" not in data
        return httpx.Response(200,json={**data,"version":1,"skus":rows*2 if fault=="duplicate" else rows})
    consumer=ClosureConsumer(SimpleNamespace(store=None),settings,transport=httpx.MockTransport(handler))
    with consumer.client:
        if status==200:
            assert fetch_quote(consumer,"manual:1","121",ref)["skus"][0]["price"]=="37.10"
        else:
            with pytest.raises(HTTPException) as exc:
                fetch_quote(consumer,"manual:1","121",ref)
            assert exc.value.status_code==status
