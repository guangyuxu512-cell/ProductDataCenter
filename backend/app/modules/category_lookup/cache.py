"""Private runtime cache for category data and short-lived precheck metadata.

Never persist cookies or full Session contents. Product task metadata uses a
separate namespace; titles and image URLs are removed after completion, and
the idempotency receipt is retained temporarily for safe delivery retries.
"""
from __future__ import annotations

import json
import hashlib
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class CacheUnavailable(Exception):
    pass


SCHEMA_FORMAT_VERSION = 5
# Keep old partial trees untouched so rollback can still read its own format.
TREE_CACHE_KIND = "tree_complete_v2"
SKU_RULE_CACHE_KIND = "sku_rule_v1"
DOUYIN_SKU_CACHE_KIND = "douyin_sku_rule_v1"


def _schema_signature(attributes: list[dict]) -> list[str]:
    """Compare rules independently of platform field and option ordering."""
    signature = []
    for original in attributes:
        field = dict(original)
        options = field.get("options")
        if isinstance(options, list):
            field["options"] = sorted(options, key=lambda item: json.dumps(
                item, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        signature.append(json.dumps(field, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return sorted(signature)


class CategoryCache:
    def __init__(self, path: Path | None):
        self.path = path

    def _connect(self):
        if self.path is None:
            raise CacheUnavailable()
        db = None
        try:
            db = sqlite3.connect(str(self.path), timeout=10)
            db.execute("""CREATE TABLE IF NOT EXISTS category_cache (
                kind TEXT NOT NULL, shop_id TEXT NOT NULL, cache_key TEXT NOT NULL,
                payload TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(kind, shop_id, cache_key))""")
            db.execute("""CREATE TABLE IF NOT EXISTS category_cache_meta (
                name TEXT PRIMARY KEY, version INTEGER NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO category_cache_meta(name, version) VALUES ('tree', 0)")
            db.commit()
            return db
        except (sqlite3.Error, OSError):
            if db is not None:
                db.close()
            raise CacheUnavailable() from None

    @contextmanager
    def _transaction(self):
        db = self._connect()
        try:
            with db:
                yield db
        finally:
            db.close()

    def get(self, kind: str, shop_id: str, key: str):
        try:
            cache_kind = TREE_CACHE_KIND if kind == "tree" else kind
            with self._transaction() as db:
                row = db.execute("SELECT payload FROM category_cache WHERE kind=? AND shop_id=? AND cache_key=?",
                                 (cache_kind, shop_id, key)).fetchone()
            value = json.loads(row[0]) if row else None
            if kind != "schema" or value is None:
                return value
            # Older rows discarded nested material options, picture rules or
            # the per-unit validation needed by supported measure controls.
            # Treat each as one miss; a successful refreshed schema replaces
            # it and normal persistent caching resumes.
            if (not isinstance(value, dict) or value.get("formatVersion") != SCHEMA_FORMAT_VERSION
                    or not isinstance(value.get("attributes"), list)):
                return None
            return value["attributes"]
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def put_worker_result(self, task_id: str, value: dict) -> None:
        """Retain only a short-lived, sanitized result for an interactive lookup."""
        try:
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            with self._transaction() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM category_cache WHERE kind='worker_result' "
                           "AND updated_at < datetime('now', '-10 minutes')")
                row = db.execute("SELECT payload FROM category_cache WHERE kind='worker_result' "
                                 "AND shop_id='worker' AND cache_key=?", (task_id,)).fetchone()
                if row is not None and row[0] != payload:
                    raise ValueError("conflicting worker result")
                db.execute("INSERT OR IGNORE INTO category_cache(kind,shop_id,cache_key,payload) "
                           "VALUES ('worker_result','worker',?,?)", (task_id, payload))
        except (sqlite3.Error, OSError, TypeError):
            raise CacheUnavailable() from None

    def take_worker_result(self, task_id: str):
        try:
            with self._transaction() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT payload FROM category_cache WHERE kind='worker_result' "
                                 "AND shop_id='worker' AND cache_key=?", (task_id,)).fetchone()
                if row is not None:
                    db.execute("DELETE FROM category_cache WHERE kind='worker_result' "
                               "AND shop_id='worker' AND cache_key=?", (task_id,))
            return json.loads(row[0]) if row else None
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def tree_version(self) -> int:
        try:
            with self._transaction() as db:
                return int(db.execute("SELECT version FROM category_cache_meta WHERE name='tree'").fetchone()[0])
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def tree_branches(self, parents: list[str]) -> dict[str, dict[str, list]]:
        """Read cached tree branches grouped by shop, without a platform request."""
        if not parents:
            return {}
        try:
            placeholders = ",".join("?" for _ in parents)
            with self._transaction() as db:
                rows = db.execute(
                    f"SELECT shop_id, cache_key, payload FROM category_cache "
                    f"WHERE kind=? AND cache_key IN ({placeholders}) ORDER BY shop_id",
                    (TREE_CACHE_KIND, *parents),
                ).fetchall()
            shops: dict[str, dict[str, list]] = {}
            for shop, parent, raw in rows:
                try:
                    value = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(value, list):
                    shops.setdefault(shop, {})[parent] = value
            return shops
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def sku_rules(self, category_id: str) -> list[dict]:
        """Read bounded, shop-specific rule definitions for one category."""
        try:
            with self._transaction() as db:
                rows = db.execute("SELECT payload FROM category_cache WHERE kind=? AND cache_key=? "
                                  "ORDER BY updated_at DESC LIMIT 500", (SKU_RULE_CACHE_KIND, category_id)).fetchall()
            values = []
            for (raw,) in rows:
                try:
                    value = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(value, dict):
                    values.append(value)
            return values
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    @staticmethod
    def _douyin_request_key(category_id: str, product_id: str, revision: int) -> str:
        value = json.dumps([category_id, product_id, revision], ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def reserve_douyin_sku(self, category_id: str, product_id: str, revision: int) -> int:
        """Fence late results across products while keeping retry IDs stable."""
        key = self._douyin_request_key(category_id, product_id, revision)
        name = "douyin-sku:" + category_id
        try:
            with self._transaction() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM category_cache WHERE kind='douyin_sku_request' "
                           "AND updated_at < datetime('now', '-7 days')")
                row = db.execute("SELECT payload FROM category_cache WHERE kind='douyin_sku_request' "
                                 "AND shop_id='request' AND cache_key=?", (key,)).fetchone()
                if row is not None:
                    return int(row[0])
                db.execute("INSERT OR IGNORE INTO category_cache_meta(name,version) VALUES (?,0)", (name,))
                db.execute("UPDATE category_cache_meta SET version=version+1 WHERE name=?", (name,))
                generation = int(db.execute("SELECT version FROM category_cache_meta WHERE name=?", (name,)).fetchone()[0])
                db.execute("INSERT INTO category_cache(kind,shop_id,cache_key,payload) "
                           "VALUES ('douyin_sku_request','request',?,?)", (key, str(generation)))
                return generation
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def put_douyin_sku(self, shop_id: str, category_id: str, product_id: str, revision: int, rule: dict) -> bool:
        """Cache a completed current result only if no later result already won."""
        key = self._douyin_request_key(category_id, product_id, revision)
        try:
            with self._transaction() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT payload FROM category_cache WHERE kind='douyin_sku_request' "
                                 "AND shop_id='request' AND cache_key=?", (key,)).fetchone()
                if row is None:
                    return False
                generation = int(row[0])
                current = db.execute("SELECT payload FROM category_cache WHERE kind=? AND shop_id=? AND cache_key=?",
                                     (DOUYIN_SKU_CACHE_KIND, shop_id, category_id)).fetchone()
                previous = json.loads(current[0]) if current else None
                if isinstance(previous, dict) and int(previous.get("generation", 0)) >= generation:
                    return False
                payload = json.dumps({"generation": generation, "rule": rule}, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False)
                db.execute("INSERT INTO category_cache(kind,shop_id,cache_key,payload) VALUES (?,?,?,?) "
                           "ON CONFLICT(kind,shop_id,cache_key) DO UPDATE SET "
                           "payload=excluded.payload,updated_at=CURRENT_TIMESTAMP",
                           (DOUYIN_SKU_CACHE_KIND, shop_id, category_id, payload))
                return True
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def fresh_douyin_sku_rules(self, category_id: str, shop_ids: list[str] | None = None) -> list[dict]:
        try:
            if shop_ids is not None and not shop_ids:
                return []
            if shop_ids is not None and len(shop_ids) > 500:
                raise CacheUnavailable()
            shop_filter = " AND shop_id IN (" + ",".join("?" for _ in shop_ids) + ")" if shop_ids is not None else ""
            params = (DOUYIN_SKU_CACHE_KIND, category_id, *(shop_ids or []))
            with self._transaction() as db:
                rows = db.execute("SELECT payload FROM category_cache WHERE kind=? AND cache_key=? "
                                  "AND updated_at >= datetime('now', '-1 day')" + shop_filter + " LIMIT 501",
                                  params).fetchall()
            if len(rows) > 500:
                raise CacheUnavailable()
            values = [json.loads(row[0]) for row in rows]
            return [row["rule"] for row in values if isinstance(row, dict) and isinstance(row.get("rule"), dict)]
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def fresh_douyin_sku_rule(self, shop_id: str, category_id: str) -> dict | None:
        """Never substitute a different shop's definitions for this shop."""
        try:
            with self._transaction() as db:
                row = db.execute("SELECT payload FROM category_cache WHERE kind=? AND shop_id=? AND cache_key=? "
                                 "AND updated_at >= datetime('now', '-1 day')",
                                 (DOUYIN_SKU_CACHE_KIND, shop_id, category_id)).fetchone()
            value = json.loads(row[0]) if row else None
            return value["rule"] if isinstance(value, dict) and isinstance(value.get("rule"), dict) else None
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def sku_rule_generation(self, scope: str, category_id: str) -> int:
        name = f"sku:{scope}:{category_id}"
        try:
            with self._transaction() as db:
                row = db.execute("SELECT version FROM category_cache_meta WHERE name=?", (name,)).fetchone()
            return int(row[0]) if row else 0
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def put_sku_rule(self, scope: str, category_id: str, value: dict, expected_generation: int) -> bool:
        """An older in-flight fetch must not replace a newer category rule."""
        name = f"sku:{scope}:{category_id}"
        try:
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            with self._transaction() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT version FROM category_cache_meta WHERE name=?", (name,)).fetchone()
                current = int(row[0]) if row else 0
                if current != expected_generation:
                    return False
                db.execute("INSERT INTO category_cache_meta(name,version) VALUES (?,?) "
                           "ON CONFLICT(name) DO UPDATE SET version=excluded.version", (name, current + 1))
                db.execute("INSERT INTO category_cache(kind,shop_id,cache_key,payload) VALUES (?,?,?,?) "
                           "ON CONFLICT(kind,shop_id,cache_key) DO UPDATE SET "
                           "payload=excluded.payload, updated_at=CURRENT_TIMESTAMP",
                           (SKU_RULE_CACHE_KIND, scope, category_id, payload))
                return True
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def schema_version(self, key: str) -> int:
        try:
            with self._transaction() as db:
                db.execute("INSERT OR IGNORE INTO category_cache_meta(name, version) VALUES (?, 0)", ("schema:" + key,))
                return int(db.execute("SELECT version FROM category_cache_meta WHERE name=?", ("schema:" + key,)).fetchone()[0])
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def invalidate_changed_schema(self, shop_id: str, key: str, attributes: list[dict]) -> bool:
        """Invalidate cached forms for a category after that shop's form changes.

        Never write a precheck response into the cache: it may have started before
        a manual refresh. The version fence also prevents older in-flight reads
        from repopulating the invalidated category.
        """
        try:
            live_signature = _schema_signature(attributes)
            with self._transaction() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT payload FROM category_cache WHERE kind='schema' AND shop_id=? AND cache_key=?",
                                 (shop_id, key)).fetchone()
                if row is None:
                    return False
                cached = json.loads(row[0])
                if (not isinstance(cached, dict) or cached.get("formatVersion") != SCHEMA_FORMAT_VERSION
                        or not isinstance(cached.get("attributes"), list)):
                    return False
                if _schema_signature(cached["attributes"]) == live_signature:
                    return False
                db.execute("INSERT OR IGNORE INTO category_cache_meta(name,version) VALUES (?,0)", ("schema:" + key,))
                db.execute("UPDATE category_cache_meta SET version=version+1 WHERE name=?", ("schema:" + key,))
                db.execute("DELETE FROM category_cache WHERE kind='schema' AND cache_key=?", (key,))
                return True
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None

    def put(self, kind: str, shop_id: str, key: str, value, *,
            tree_version: int | None = None, refresh_tree: bool = False,
            refresh_schema: bool = False, schema_version: int | None = None) -> None:
        try:
            stored = ({"formatVersion": SCHEMA_FORMAT_VERSION, "attributes": value}
                      if kind == "schema" else value)
            cache_kind = TREE_CACHE_KIND if kind == "tree" else kind
            payload = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
            with self._transaction() as db:
                db.execute("BEGIN IMMEDIATE")
                if refresh_tree:
                    db.execute("UPDATE category_cache_meta SET version=version+1 WHERE name='tree'")
                    db.execute("DELETE FROM category_cache WHERE kind IN (?, 'tree_probe')", (TREE_CACHE_KIND,))
                elif kind == 'tree' and tree_version is not None:
                    current = int(db.execute("SELECT version FROM category_cache_meta WHERE name='tree'").fetchone()[0])
                    if current != tree_version:
                        return
                if refresh_schema:
                    db.execute("INSERT OR IGNORE INTO category_cache_meta(name, version) VALUES (?, 0)", ("schema:" + key,))
                    db.execute("UPDATE category_cache_meta SET version=version+1 WHERE name=?", ("schema:" + key,))
                    db.execute("DELETE FROM category_cache WHERE kind='schema' AND cache_key=?", (key,))
                elif kind == 'schema' and schema_version is not None:
                    row = db.execute("SELECT version FROM category_cache_meta WHERE name=?", ("schema:" + key,)).fetchone()
                    if row is None or int(row[0]) != schema_version:
                        return
                db.execute("""INSERT INTO category_cache(kind,shop_id,cache_key,payload) VALUES (?,?,?,?)
                    ON CONFLICT(kind,shop_id,cache_key) DO UPDATE SET
                    payload=excluded.payload, updated_at=CURRENT_TIMESTAMP""", (cache_kind, shop_id, key, payload))
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise CacheUnavailable() from None
