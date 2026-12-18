"""Compare restored SQLite snapshots. No HTTP, task submission, replay or move."""
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from .schemas import Receipt
from .store import digest


def _open(path):
    db = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def _key(r):
    return (r.taskId, r.workerId, r.libraryBase, str(r.batchId), r.jstShopId, str(r.groupId),
            r.productId, r.expectedProductVersion, r.saleType, str(r.attemptId))


def audit(product_db, relay_db, relay, library):
    """Compare exact target sets, event payloads and latest per attempt. Never infer missing targets."""
    source = hashlib.sha256((relay + "\0" + library).encode()).hexdigest()
    with closing(_open(product_db)) as pdc, closing(_open(relay_db)) as remote:
        expected = {}
        duplicates = 0
        for t in remote.execute("""SELECT id,worker_id,payload FROM tasks
                WHERE json_extract(payload,'$.closure.libraryBase')=?""", (library,)):
            job = json.loads(t["payload"])
            for target in job["targets"]:
                for item in target["products"]:
                    key = (t["id"], t["worker_id"], library, job["closure"]["batchId"], target["shopId"],
                           target["groupId"], item["productId"], item["productVersion"], job["saleType"], item["attemptId"])
                    duplicates += key in expected
                    expected[key] = item.get("retryOfAttemptId")
        attempts = {}
        for row in remote.execute("""SELECT task_id,worker_id,library_base,batch_id,shop_id,group_id,
                product_id,product_version,sale_type,attempt_id,attempt,revision,outcome
                FROM listing_closure_attempts WHERE library_base=?""", (library,)):
            attempts[tuple(row[:10])] = tuple(row[10:])
        remote_events = {}
        latest = {}
        errors = Counter()
        for e in remote.execute("SELECT sequence,event_id,body FROM listing_closure_events WHERE library_base=?", (library,)):
            r = Receipt.model_validate({**json.loads(e["body"]), "cursor": str(e["sequence"])})
            key = _key(r)
            if r.eventId != e["event_id"] or key not in attempts or r.attempt != attempts[key][0]:
                errors["identity"] += 1
                continue
            remote_events[r.eventId] = digest(r.model_dump(mode="json"))
            if key not in latest or r.revision > latest[key].revision:
                latest[key] = r
        local = {}
        unresolved = 0
        for e in pdc.execute("SELECT * FROM closure_events WHERE source=?", (source,)):
            r = Receipt.model_validate_json(e["payload"])
            checksum = digest(r.model_dump(mode="json"))
            if (r.eventId != e["event_id"] or r.libraryBase != library or e["event_hash"] != checksum
                    or str(r.attemptId) != e["attempt_id"] or int(r.cursor) != e["cursor"] or e["applied"] < 0):
                errors["localConflict"] += 1
            local[r.eventId] = checksum
            unresolved += int(e["applied"] == 0)
        errors["duplicateTarget"] = duplicates
        errors["differentTargets"] = len(expected.keys() ^ attempts.keys())
        errors["missingLocal"] = len(remote_events.keys() - local.keys())
        errors["extraLocal"] = len(local.keys() - remote_events.keys())
        errors["contentConflict"] = sum(local[k] != remote_events[k] for k in local.keys() & remote_events.keys())
        previous = {(k[3],k[4],k[6],v[0]): k[9] for k,v in attempts.items()}
        for key, (number, revision, outcome) in attempts.items():
            if expected.get(key) != previous.get((key[3],key[4],key[6],number-1)) or (
                    number > 1 and not expected.get(key)):
                errors["retryChain"] += 1
            if key not in latest or (latest[key].revision,latest[key].outcome) != (revision,outcome):
                errors["missingOrStale"] += 1
        if not expected or not remote_events:
            errors["noEvidence"] += 1
        return {"matched": not any(errors.values()), "differences": {k:v for k,v in errors.items() if v},
                "batches": len({k[3] for k in expected}), "attempts": len(attempts), "events": len(local),
                "unapplied": unresolved, "latestByAttempt": dict(Counter(r.outcome for r in latest.values())),
                "productsWithWarehouseReceipt": len({r.productId for r in latest.values() if r.outcome == "warehouse_saved"}),
                "confirmedPlatformProducts": sum(r.revision == 3 and r.platform is not None for r in latest.values())}
