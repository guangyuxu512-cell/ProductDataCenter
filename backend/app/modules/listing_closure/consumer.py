"""Read scoped relay pages inside the product service; no separate worker."""
import hashlib
import json
import logging
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit

import httpx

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
        self.thread = Thread(target=self.run, name="product-listing-receipts", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=8)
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

    def poll_once(self):
        relay, library, token, source, authority = self._connection()
        cursor = self.service.store.cursor(source)
        try:
            with self.client.stream("GET", relay + "/listing-api/v1/closure/receipts",
                    params={"libraryBase": library, "after": cursor, "limit": 100},
                    headers={"Authorization": "Bearer " + token}) as response:
                if response.status_code != 200:
                    raise ClosureError(503, "上架回执暂不可读取")
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > 2 * 1024 * 1024:
                        raise ClosureError(502, "上架回执超过大小限制")
                page = json.loads(content)
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise ClosureError(503, "上架回执暂不可读取") from None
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
            if self.settings.enable_group_writes:
                try:
                    self.service.schedule_moves()
                    self.service.reconcile_pending()
                except Exception:
                    log.warning("上架分组处理暂不可用，稍后重试")
            self.stop_event.wait(0.1 if more else 5)
