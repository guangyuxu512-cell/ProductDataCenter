"""Build and sign the fixed precheck request without receiving a Cookie."""
from __future__ import annotations

import json
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from .pure_signer import generate


class SigningFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_agent: str = Field(min_length=1, max_length=2048)
    ms_token: SecretStr | None = None
    verify_fp: SecretStr | None = None

    @field_validator("user_agent")
    @classmethod
    def safe_user_agent(cls, value):
        if any(char in value for char in "\r\n\x00"):
            raise ValueError("invalid signing fields")
        return value

    @field_validator("ms_token", "verify_fp")
    @classmethod
    def safe_field(cls, value):
        if value is not None:
            raw = value.get_secret_value()
            if not raw or len(raw) > 4096 or any(ord(char) < 33 or ord(char) == 127 for char in raw):
                raise ValueError("invalid signing fields")
        return value


def sign_task(task: dict, fields: SigningFields, *, signer=generate) -> dict[str, str]:
    """Sign the exact query and body described by a currently leased task."""
    operation = task["operation"]
    values = task["params"]
    lid = {"schema": "029388877158", "tree": "197362053948",
           "search": "165756507732", "predict": "209821032275"}[operation]
    params = {"appid": "1", "_bid": "ffa_goods", "_lid": lid}
    if fields.verify_fp:
        fingerprint = fields.verify_fp.get_secret_value()
        params.update({"verifyFp": fingerprint, "fp": fingerprint})
    if fields.ms_token:
        params["msToken"] = fields.ms_token.get_secret_value()
    if operation == "schema":
        path = "/product/tproduct/getSchema"
        payload = {"context": {"feature": {"session_publish_id": "helper_" + uuid4().hex,
                                             "image_smart_publish_info": "[]"},
                               "operation_type": "select_normal,normal", "category_id": values["category_id"], "ability": []},
                   "model": {"pic": {"value": []}, "title": {"value": values["title"]},
                             "goods_category_appeal": {"value": False}},
                   "appid": 1, "_bid": "ffa_goods", "_lid": lid}
    elif operation == "predict":
        path = "/product/tproduct/predictCategoryN"
        payload = {"scene": "predict_by_title_and_img", "pic": [{"url": values["image_url"]}],
                   "title": values["title"], "publish_id": "helper_" + uuid4().hex,
                   "is_auction_or_mass": False, "appid": 1, "_bid": "ffa_goods", "_lid": "209821037550"}
    elif operation == "tree":
        path, payload = "/product/tproduct/categoryOptionsN", None
        params.update({"cid": values["category_id"], "display_all": "1" if values.get("full_category_tree") else "0"})
    else:
        path, payload = "/product/tproduct/searchCategoryN", None
        params.update({"key": values["title"], "search_type": "1"})
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) if payload is not None else ""
    url = httpx.URL("https://fxg.jinritemai.com" + path, params=params)
    signature = signer(url.query.decode("ascii"), fields.user_agent, body=body.encode("utf-8"), aid=4272, page_id=6241)
    if not isinstance(signature, str) or not signature:
        raise ValueError("signing failed")
    return {"url": str(url.copy_add_param("a_bogus", signature)), "body": body}
