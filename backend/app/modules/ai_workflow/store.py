"""Service-owned workflow state on the existing private persistent mount.

The collector owns PostgreSQL migrations; do not add columns to product
packages or collector tables. Each product has one bounded state record.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Iterator

from pydantic import BaseModel, ConfigDict, Field, model_validator
from uuid import UUID


class WorkflowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(default=0, ge=0)
    enabled: bool = False
    maxFailures: int = Field(default=3, ge=1, le=20)
    manualGroupId: UUID | None = None
    excludedGroupIds: list[UUID] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def validate_config(self):
        if self.enabled and self.manualGroupId is None:
            raise ValueError("启用前请选择待人工处理分组")
        if len(set(self.excludedGroupIds)) != len(self.excludedGroupIds):
            raise ValueError("排除分组重复")
        if self.manualGroupId and self.manualGroupId in self.excludedGroupIds:
            raise ValueError("待人工处理分组不能同时排除")
        return self


class WorkflowStoreUnavailable(Exception):
    pass


class WorkflowConfigConflict(Exception):
    pass


# A product can have active reviews on several kinds. Only current heads
# qualify, never resolved entries still present in the history.
_REVIEW_FILTER = """status IN ('manual','conflict','routing','review')
    OR json_extract(payload,'$.legacyReview') IS NOT NULL
    OR instr(json_extract(payload,'$.ledgerHeads'),'"state":"review"')>0"""
_REVIEW_INDEX = "CREATE INDEX IF NOT EXISTS workflow_review_candidates ON workflow_state(product_id) WHERE " + _REVIEW_FILTER
REVIEW_SQL = f"SELECT product_id FROM workflow_state INDEXED BY workflow_review_candidates WHERE {_REVIEW_FILTER}"


class WorkflowStore:
    def __init__(self, path: Path | None, *, reporting_enabled: bool = False, ledger_source: str | None = None):
        self.path = Path(path) if path else None
        self.reporting_enabled = reporting_enabled
        self.ledger_source = ledger_source

    def _open(self, create: bool):
        if self.path is None or self.path.is_symlink():
            raise WorkflowStoreUnavailable()
        try:
            if not create and not self.path.exists():
                return None
            if create:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_mode & 0o077):
                raise WorkflowStoreUnavailable()
            db = sqlite3.connect(str(self.path), timeout=15)
            if create:
                db.execute("CREATE TABLE IF NOT EXISTS workflow_config (id INTEGER PRIMARY KEY CHECK(id=1), "
                           "version INTEGER NOT NULL, payload TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS workflow_state (product_id TEXT PRIMARY KEY, "
                           "status TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL)")
                db.execute(_REVIEW_INDEX)
                if self.reporting_enabled or self.ledger_source:
                    db.execute("CREATE TABLE IF NOT EXISTS workflow_reporting_outbox ("
                               "sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, "
                               "payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', "
                               "attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0, "
                               "lease_id TEXT, lease_until REAL, last_error TEXT, accepted_at TEXT)")
                    db.execute("CREATE INDEX IF NOT EXISTS workflow_reporting_order "
                               "ON workflow_reporting_outbox(status,sequence)")
                if self.ledger_source:
                    db.execute("CREATE INDEX IF NOT EXISTS workflow_ledger_delivery "
                               "ON workflow_reporting_outbox(sequence) WHERE status IN ('ledger','precheck')")
                    db.execute("CREATE INDEX IF NOT EXISTS workflow_precheck_round ON workflow_reporting_outbox("
                               "json_extract(payload,'$.precheck.productId'),json_extract(payload,'$.precheck.revision')) "
                               "WHERE status='precheck'")
                if self.reporting_enabled:
                    db.execute("CREATE TABLE IF NOT EXISTS workflow_reporting_snapshot_meta ("
                               "collection TEXT PRIMARY KEY, sequence INTEGER NOT NULL, last_sample_at REAL NOT NULL, "
                               "blocked_reason TEXT)")
                    db.execute("CREATE TABLE IF NOT EXISTS workflow_reporting_snapshots ("
                               "snapshot_id TEXT PRIMARY KEY, snapshot_sequence INTEGER NOT NULL UNIQUE, "
                               "occurred_at TEXT NOT NULL, part_count INTEGER NOT NULL)")
                    db.execute("CREATE TABLE IF NOT EXISTS workflow_reporting_snapshot_parts ("
                               "event_id TEXT PRIMARY KEY, snapshot_sequence INTEGER NOT NULL, "
                               "part_index INTEGER NOT NULL, UNIQUE(snapshot_sequence,part_index))")
                    db.execute("CREATE TABLE IF NOT EXISTS workflow_reporting_group_state ("
                               "group_id TEXT NOT NULL, actor_id TEXT NOT NULL, state_sequence INTEGER NOT NULL, "
                               "delivered_sequence INTEGER NOT NULL DEFAULT 0, blocked_reason TEXT, "
                               "PRIMARY KEY(group_id,actor_id))")
                    db.execute("CREATE TABLE IF NOT EXISTS workflow_reporting_group_events ("
                               "event_id TEXT PRIMARY KEY, group_id TEXT NOT NULL, actor_id TEXT NOT NULL, "
                               "state_sequence INTEGER NOT NULL, request_digest TEXT NOT NULL, receipt TEXT NOT NULL, "
                               "UNIQUE(group_id,actor_id,state_sequence))")
                db.commit()
            return db
        except (OSError, sqlite3.Error):
            raise WorkflowStoreUnavailable() from None

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        db = self._open(True)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except (sqlite3.Error, OSError, ValueError, TypeError):
            db.rollback()
            raise WorkflowStoreUnavailable() from None
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def config(self) -> WorkflowConfig:
        db = self._open(False)
        if db is None:
            return WorkflowConfig()
        try:
            row = db.execute("SELECT version,payload FROM workflow_config WHERE id=1").fetchone()
            return WorkflowConfig(version=row[0], **json.loads(row[1])) if row else WorkflowConfig()
        except (sqlite3.Error, ValueError, TypeError):
            raise WorkflowStoreUnavailable() from None
        finally:
            db.close()

    def save_config(self, config: WorkflowConfig) -> WorkflowConfig:
        try:
            with self.transaction() as db:
                row = db.execute("SELECT version FROM workflow_config WHERE id=1").fetchone()
                version = row[0] if row else 0
                if version != config.version:
                    raise WorkflowConfigConflict()
                payload = config.model_dump(mode="json", exclude={"version"})
                db.execute("INSERT INTO workflow_config VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET "
                           "version=excluded.version,payload=excluded.payload", (version + 1, json.dumps(payload)))
                return WorkflowConfig(version=version + 1, **payload)
        except (sqlite3.Error, OSError):
            raise WorkflowStoreUnavailable() from None

    @staticmethod
    def get_locked(db: sqlite3.Connection, product_id: str) -> dict | None:
        row = db.execute("SELECT payload FROM workflow_state WHERE product_id=?", (product_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def config_locked(db: sqlite3.Connection) -> WorkflowConfig:
        row = db.execute("SELECT version,payload FROM workflow_config WHERE id=1").fetchone()
        return WorkflowConfig(version=row[0], **json.loads(row[1])) if row else WorkflowConfig()

    @staticmethod
    def put_locked(db: sqlite3.Connection, state: dict) -> None:
        # Keep a bounded history. Latest failures and their source remain when
        # a product moves to manual handling or a later stage.
        state["history"] = state.get("history", [])[-20:]
        db.execute("INSERT INTO workflow_state VALUES(?,?,?,?) ON CONFLICT(product_id) DO UPDATE SET "
                   "status=excluded.status,payload=excluded.payload,updated_at=excluded.updated_at",
                   (state["productId"], state["status"], json.dumps(state, ensure_ascii=False, separators=(",", ":")),
                    state["updatedAt"]))

    def enqueue_locked(self, db: sqlite3.Connection, event: dict, *, force: bool = False) -> None:
        """Persist immutable reporting data in the workflow state transaction."""
        if not self.reporting_enabled and not force:
            return
        payload = json.dumps(event, ensure_ascii=True, separators=(",", ":"))
        db.execute("INSERT INTO workflow_reporting_outbox(event_id,payload) VALUES(?,?)",
                   (event["eventId"], payload))

    def read(self, product_ids: list[str]) -> dict[str, dict]:
        if not product_ids:
            return {}
        db = self._open(False)
        if db is None:
            return {}
        try:
            marks = ",".join("?" for _ in product_ids)
            return {row[0]: json.loads(row[1]) for row in db.execute(
                f"SELECT product_id,payload FROM workflow_state WHERE product_id IN ({marks})", product_ids)}
        except (sqlite3.Error, ValueError, TypeError):
            raise WorkflowStoreUnavailable() from None
        finally:
            db.close()

    def review_ids(self) -> list[str]:
        db = self._open(False)
        if db is None:
            return []
        try:
            # Upgrade untouched local stores on first use, never rebuild from history.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_review_candidates'").fetchone():
                db.execute(_REVIEW_INDEX)
            return [row[0] for row in db.execute(REVIEW_SQL)]
        except sqlite3.Error:
            raise WorkflowStoreUnavailable() from None
        finally:
            db.close()
