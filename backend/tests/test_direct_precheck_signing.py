import json
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from app.modules.prechecks.direct_signing import SigningFields, sign_task


@pytest.mark.parametrize("operation,path", [
    ("schema", "/product/tproduct/getSchema"),
    ("tree", "/product/tproduct/categoryOptionsN"),
    ("search", "/product/tproduct/searchCategoryN"),
    ("predict", "/product/tproduct/predictCategoryN"),
])
def test_signs_only_the_fixed_task_request_without_cookie(operation, path):
    calls = []
    def signer(query, user_agent, **kwargs):
        calls.append((query, user_agent, kwargs))
        return "synthetic-signature"
    task = {"operation": operation, "params": {"category_id": "123", "title": "测试商品",
            "image_url": "https://example.test/a.png", "full_category_tree": True}}
    fields = SigningFields(user_agent="synthetic-agent", ms_token="synthetic-ms-token",
                           verify_fp="synthetic-fingerprint")
    signed = sign_task(task, fields, signer=signer)
    target = urlsplit(signed["url"])
    assert target.scheme == "https" and target.hostname == "fxg.jinritemai.com" and target.path == path
    assert parse_qs(target.query)["a_bogus"] == ["synthetic-signature"]
    assert calls[0][1] == "synthetic-agent"
    assert calls[0][2]["body"] == signed["body"].encode("utf-8")
    assert calls[0][2]["aid"] == 4272 and calls[0][2]["page_id"] == 6241
    assert "cookie" not in calls[0][2]
    if operation == "schema":
        assert json.loads(signed["body"])["context"]["category_id"] == "123"
    if operation == "tree":
        assert parse_qs(target.query)["display_all"] == ["1"]


def test_actual_pure_signer_produces_signature():
    task = {"operation": "schema", "params": {"category_id": "123", "title": "fixture"}}
    signed = sign_task(task, SigningFields(user_agent="Mozilla/5.0 synthetic"))
    assert parse_qs(urlsplit(signed["url"]).query)["a_bogus"]


def test_signing_fields_reject_complete_cookie_and_header_injection():
    with pytest.raises(ValidationError):
        SigningFields(user_agent="synthetic", cookie="synthetic-cookie")
    with pytest.raises(ValidationError):
        SigningFields(user_agent="synthetic\r\nheader")
