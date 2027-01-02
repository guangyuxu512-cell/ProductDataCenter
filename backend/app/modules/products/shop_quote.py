"""Read only. Reuse the service identities and shop mapping used by listing receipts."""
import re

import httpx
from fastapi import HTTPException

from ..ledger_client import ledger_request
from ..listing_closure.store import ClosureError


def fetch_quote(consumer, product_id, shop, ref):
    if not ref or ref.get("costVersion") != 1 or not re.fullmatch(r"[1-9][0-9]{0,31}", shop):
        raise HTTPException(422, "商品或店铺不适用逐店定价")
    if not consumer or not consumer.settings.listing_ledger_enabled:
        raise HTTPException(503, "上架连接暂不可用")
    try:
        relay, library, credential, _, _ = consumer._connection()
        link = consumer._get(relay, credential, "trace/shop-bindings", {"libraryBase":library, "jstShopId":shop})
        if (not isinstance(link, dict) or set(link) != {"jstShopId", "platformShopId"} or link.get("jstShopId") != shop
                or not re.fullmatch(r"[1-9][0-9]{0,31}", link.get("platformShopId") or "")):
            raise HTTPException(409, "聚水潭店铺尚未核对抖店编号")
        payload = {k: ref[k] for k in ("candidateId", "captureVersion", "draftHash")}
        payload.update(source=consumer.settings.listing_ledger_source, productId=product_id, **link)
        request = ledger_request(consumer.client, consumer.settings, consumer.settings.listing_ledger_token_file)
        additions = {code: {"goodsCost": ref["goodsCosts"][code], "shipping": fee}
                     for code, fee in ref.get("addedShipping", {}).items()}
        body = {**payload, "addedSkus": additions} if additions else payload
        result = request("POST", "/listing-quote", json=body)
        if (not isinstance(result, dict) or any(result.get(k) != v for k, v in payload.items())
                or not result.get("skus") or len(result["skus"]) != len(ref["goodsCosts"])
                or {row["merchantCode"]: row["goodsCost"] for row in result["skus"]} != ref["goodsCosts"]
                or any(row["merchantCode"] in additions and
                       (row.get("shipping") != additions[row["merchantCode"]]["shipping"] or row.get("quantity") != 1)
                       for row in result["skus"])):
            raise HTTPException(409, "报价与店铺或商品货款不一致")
        return result
    except ClosureError as error:
        if error.status in (403, 409, 422):
            raise HTTPException(409, "请核对店铺定价、实际运费和商品转入记录") from None
        raise HTTPException(503, "店铺报价暂不可用") from None
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
        raise HTTPException(503, "店铺报价暂未确认") from None
