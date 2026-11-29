"""Freshness and consensus for sanitized, shop-scoped SKU definitions."""
from __future__ import annotations

import json
import time
from typing import Any

from app.modules.category_lookup.cache import CategoryCache

MAX_AGE_SECONDS = 24 * 60 * 60


def fresh_rule(value: Any, now: int | None = None) -> bool:
    if (not isinstance(value, dict) or value.get("formatVersion") != 1 or
            not isinstance(value.get("rule"), dict) or not isinstance(value.get("shopName"), str)):
        return False
    created = value.get("fetchedAt")
    current = int(time.time()) if now is None else now
    return type(created) is int and 0 <= current - created < MAX_AGE_SECONDS


def choose_cached_rule(values: list[dict], now: int | None = None) -> dict | None:
    rows = [row for row in values if fresh_rule(row, now)]
    if not rows:
        return None
    signatures = {json.dumps(row["rule"], ensure_ascii=False, sort_keys=True, separators=(",", ":")) for row in rows}
    return rows[0] if len(signatures) == 1 else None


def cached_category_rule(cache: CategoryCache, category_id: str, now: int | None = None) -> dict | None:
    """Without a target shop, only use mutually consistent fresh definitions."""
    return choose_cached_rule(cache.sku_rules(category_id), now)
