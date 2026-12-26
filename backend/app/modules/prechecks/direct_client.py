"""Product-owned task creation while retaining center's read-only shop list."""
from __future__ import annotations

from app.modules.central.client import (CentralApplicationClient, CentralConnectionError,
                                        CentralWorkerPrecheckTicket)
from .direct_store import DirectTaskConflict, DirectTaskStore, DirectTaskUnavailable


class DirectPrecheckClient(CentralApplicationClient):
    def __init__(self, settings, *, transport=None):
        super().__init__(settings, transport=transport)
        self.store = DirectTaskStore(settings.category_cache_file)

    def submit_worker_precheck(self, claim, category_id, title, *, delivery="central", operation="schema",
                               image_url=None, shop_id=None, full_category_tree=False,
                               require_schema_metadata=False, require_schema_hints=False,
                               require_schema_unit_rules=False, retry=None, expires_at=None, requested_device=None):
        if delivery != "product":
            raise CentralConnectionError("invalid_configuration")
        values = {"category_id": category_id, "title": title,
                  "full_category_tree": full_category_tree,
                  "require_schema_metadata": require_schema_metadata,
                  "require_schema_hints": require_schema_hints,
                  "require_schema_unit_rules": require_schema_unit_rules}
        if image_url is not None:
            values["image_url"] = image_url
        try:
            task_id = self.store.enqueue(product_id=claim["product_id"], revision=claim["revision"],
                                         operation=operation, params=values,
                                         requested_shop=str(shop_id) if shop_id is not None else None,
                                         requested_device=str(requested_device) if requested_device is not None else None,
                                         expires_at=expires_at)
        except DirectTaskConflict:
            raise CentralConnectionError("idempotency_conflict") from None
        except (DirectTaskUnavailable, ValueError, KeyError):
            raise CentralConnectionError("upstream_unavailable") from None
        return CentralWorkerPrecheckTicket(task_id=task_id, status="pending")
