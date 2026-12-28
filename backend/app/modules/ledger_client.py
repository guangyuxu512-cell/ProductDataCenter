"""Bounded, authenticated calls to the configured Operations Center ledger."""
import json
from pathlib import Path

from .listing_closure.consumer import _https_base
from .listing_closure.store import ClosureError


def ledger_request(client, settings, token_file, limit=2*1024*1024):
    base = _https_base(settings.listing_ledger_base_url, allow_path=True)
    path = Path(token_file)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2048:
        raise ClosureError(503, "账本授权不可用")
    credential = path.read_text(encoding="utf-8").strip()
    if not credential or not credential.isascii() or not credential.isprintable() or " " in credential:
        raise ClosureError(503, "账本授权不可用")

    def request(method, suffix, **kwargs):
        with client.stream(method, base+"/api/v1/task-ledger"+suffix,
                headers={"Authorization":"Bearer "+credential}, **kwargs) as response:
            if response.status_code != 200:
                raise ClosureError(response.status_code, "账本暂未确认")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > limit:
                    raise ClosureError(502, "账本响应异常")
            return json.loads(body)

    return request
