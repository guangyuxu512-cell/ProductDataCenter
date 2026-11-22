"""Durable, private proofs for bounded Worker platform retries."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import sqlite3
import time


class RetryStoreUnavailable(Exception):
    pass


class RetryStoreConflict(ValueError):
    pass


@dataclass(frozen=True)
class RetryReceipt:
    product_id: str
    revision: int
    task_id: str
    digest: str
    body: bytes = field(repr=False)
    kind: str = "platform"
    dispatched: bool = False
    created_at: int = 0
    attempts: int = 0


class PrecheckRetryStore:
    """Keep exact Worker bytes until the current product revision finishes."""

    def __init__(self, category_cache: Path | None):
        self.path = category_cache.with_name("precheck-platform-retry.sqlite3") if category_cache else None

    @contextmanager
    def _transaction(self):
        if self.path is None:
            raise RetryStoreUnavailable()
        db = None
        try:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if self.path.is_symlink() or not self.path.is_file():
                    raise RetryStoreUnavailable()
            else:
                os.close(fd)
            db = sqlite3.connect(str(self.path), timeout=10)
            db.execute("""CREATE TABLE IF NOT EXISTS precheck_retry_receipts (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id TEXT NOT NULL, revision INTEGER NOT NULL, task_id TEXT NOT NULL UNIQUE,
                digest TEXT NOT NULL, body BLOB NOT NULL, kind TEXT NOT NULL,
                dispatched INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0)""")
            with db:
                yield db
        except RetryStoreConflict:
            raise
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise RetryStoreUnavailable() from None
        finally:
            if db is not None:
                db.close()

    def put(self, product_id: str, revision: int, task_id: str, digest: str,
            body: bytes, kind: str) -> None:
        if (not isinstance(body, bytes) or not 0 < len(body) <= 8192
                or kind not in {"platform", "session"} or hashlib.sha256(body).hexdigest() != digest):
            raise RetryStoreUnavailable()
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("""SELECT product_id,revision,digest,body,kind FROM precheck_retry_receipts
                WHERE task_id=?""", (task_id,)).fetchone()
            if existing is not None:
                if existing != (product_id, revision, digest, body, kind):
                    raise RetryStoreConflict()
                return
            db.execute("""INSERT INTO precheck_retry_receipts
                (product_id,revision,task_id,digest,body,kind,created_at) VALUES (?,?,?,?,?,?,?)""",
                (product_id, revision, task_id, digest, body, kind, int(time.time())))

    def latest(self, product_id: str, revision: int) -> RetryReceipt | None:
        with self._transaction() as db:
            row = db.execute("""SELECT product_id,revision,task_id,digest,body,kind,dispatched,created_at,attempts
                FROM precheck_retry_receipts WHERE product_id=? AND revision=? ORDER BY seq DESC LIMIT 1""",
                (product_id, revision)).fetchone()
        return RetryReceipt(*row) if row else None

    def mark_dispatched(self, receipt: RetryReceipt) -> None:
        with self._transaction() as db:
            db.execute("UPDATE precheck_retry_receipts SET dispatched=1 WHERE task_id=? AND digest=?",
                       (receipt.task_id, receipt.digest))

    def record_attempt(self, receipt: RetryReceipt) -> None:
        with self._transaction() as db:
            db.execute("UPDATE precheck_retry_receipts SET attempts=attempts+1 WHERE task_id=? AND digest=?",
                       (receipt.task_id, receipt.digest))

    def clear_revision(self, product_id: str, revision: int) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM precheck_retry_receipts WHERE product_id=? AND revision=?",
                       (product_id, revision))

    def clear_older_revisions(self, product_id: str, revision: int) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM precheck_retry_receipts WHERE product_id=? AND revision<?",
                       (product_id, revision))
