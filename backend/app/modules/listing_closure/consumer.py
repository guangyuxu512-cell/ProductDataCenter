"""Read scoped relay pages inside the product service; no separate worker."""
import hashlib
import json
import logging
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit

import httpx

from . import identities
from .schemas import Receipt
from .store import ClosureError

log = logging.getLogger(__name__)


def _https_base(value, *, allow_path=False):
    parsed = urlsplit(value or "")
    try:
        _ = parsed.port
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or (not allow_path and parsed.path not in ("", "/"))
                or value.endswith("/") or any(c.isspace() for c in value) or not value.isascii()):
            raise ValueError()
        return value
    except (AttributeError, ValueError):
        raise ClosureError(503, "上架回执连接配置无效") from None


class ClosureConsumer:
    def __init__(self, service, settings, *, transport=None):
        self.service, self.settings = service, settings
        self.client = httpx.Client(timeout=6, verify=True, follow_redirects=False, trust_env=False, transport=transport)
        self.stop_event = Event()
        self.identity_after = 0
        self.shadow = None
        if getattr(settings, "listing_ledger_enabled", False):
            from .shadow import ListingShadow
            self.shadow = ListingShadow(self)
        self.thread = Thread(target=self.run, name="product-listing-receipts", daemon=True)

    def start(self):
        self.thread.start()
        if self.shadow:
            self.shadow.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=8)
        if self.shadow:
            self.shadow.thread.join(timeout=8)
        self.client.close()

    def _connection(self):
        relay = _https_base(self.settings.listing_closure_relay_base_url)
        library = _https_base(self.settings.listing_closure_library_base_url, allow_path=True)
        try:
            path = Path(self.settings.listing_closure_reader_token_file)
            if path.is_symlink():
                raise ValueError()
            token = path.read_text(encoding="utf-8").strip()
            if not token or len(token) > 2048 or any(c.isspace() or ord(c) < 33 for c in token):
                raise ValueError()
        except (TypeError, OSError, ValueError, UnicodeError):
            raise ClosureError(503, "上架回执读取凭据不可用") from None
        # A different reader scope must start its own cursor, including when a
        # token is rotated or gains access to another window.
        authority = hashlib.sha256((relay + "\0" + library).encode()).hexdigest()
        source = hashlib.sha256((authority + "\0" + token).encode()).hexdigest()
        return relay, library, token, source, authority

    def _get(self, relay, token, path, params):
        return self._read(relay, token, path, "GET", params=params)

    def _read(self, relay, token, path, method, **kwargs):
        try:
            with self.client.stream(method, relay + "/listing-api/v1/" + path, **kwargs,
                    headers={"Authorization": "Bearer " + token}) as response:
                if response.status_code == 403 and path == "trace/shop-history":
                    raise ClosureError(403, "当前商品库或店铺不在窗口的授权范围")
                if response.status_code != 200:
                    raise ClosureError(503, "上架回执暂不可读取")
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > 2 * 1024 * 1024:
                        raise ClosureError(502, "上架回执超过大小限制")
                return json.loads(content)
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise ClosureError(503, "上架回执暂不可读取") from None

    def shop_history(self, window, shop, ids):
        relay, library, token, _, _ = self._connection()
        body = dict(windowId=window, shopId=shop, productIds=ids, libraryBase=library)
        data = self._read(relay, token, "trace/shop-history", "POST", json=body)
        rows = data.get("items") if isinstance(data, dict) else None
        states = {"published", "draft_saved", "warehouse_saved", "success", "uncertain", "failed", "no_record"}
        if (not isinstance(rows, list) or data.get("shopId") != shop or len(rows) != len(ids)
                or any(not isinstance(row, dict) or row.get("productId") != pid or not isinstance(row.get("state"), str)
                       or row["state"] not in states
                       for row, pid in zip(rows, ids))):
            raise ClosureError(502, "逐店上架记录不完整，请重新核实")
        return {row["productId"]: row["state"] for row in rows}

    def sync_identity(self):
        relay, library, token, _, authority = self._connection()
        row = identities.next_check(self.service.store, authority, library, self.identity_after)
        self.identity_after = row["pos"] if row else 0
        if not row:
            return False
        receipt = Receipt.model_validate_json(row["payload"])
        if not identities.confirmed(receipt):
            return False
        page = self._get(relay, token, "trace/receipts", {"receiptId": receipt.receiptId})
        return identities.attach(self.service.store, receipt, row["evidence"], page)

    def poll_once(self):
        relay, library, token, source, authority = self._connection()
        cursor = self.service.store.cursor(source)
        page = self._get(relay, token, "closure/receipts", {"libraryBase": library, "after": cursor, "limit": 100})
        count = self.service.store.accept_page(source, library, cursor, page, event_source=authority)
        self.service.store.replay_unmatched()
        return count, page["hasMore"]

    def run(self):
        while not self.stop_event.is_set():
            more = False
            try:
                _, more = self.poll_once()
                self.service.store.set_health("ok")
            except ClosureError as error:
                try:
                    status = {409: "receipt_conflict", 502: "invalid_receipt"}.get(error.status, "relay_unavailable")
                    self.service.store.set_health(status)
                except Exception:
                    pass
                log.warning("上架回执读取失败，稍后重试")
            except Exception:
                # Do not print network response bodies or credential values.
                log.warning("上架回执读取失败，稍后重试")
            if getattr(self.settings, "listing_identity_sync_enabled", False) and not more:
                try:
                    self.sync_identity()
                except Exception:
                    log.warning("逐店平台编号暂未核实，保留原证据，稍后重查")
            if self.settings.enable_group_writes:
                try:
                    self.service.schedule_moves()
                    self.service.reconcile_pending()
                except Exception:
                    log.warning("上架分组处理暂不可用，稍后重试")
            self.stop_event.wait(0.1 if more else 5)
