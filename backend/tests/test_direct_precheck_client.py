from uuid import uuid4

import pytest

from app.core.config import Settings
from app.modules.central.client import CentralConnectionError
from app.modules.prechecks.direct_client import DirectPrecheckClient


def test_direct_submission_is_idempotent_and_never_submits_to_center(tmp_path):
    settings = Settings(_env_file=None, category_cache_file=tmp_path / "cache.sqlite3")
    client = DirectPrecheckClient(settings)
    claim = {"product_id": "fixture", "revision": 7, "attempts": 1}
    first = client.submit_worker_precheck(claim, "123", "fixture", delivery="product", require_schema_metadata=True)
    second = client.submit_worker_precheck({**claim, "attempts": 2}, "123", "fixture",
                                           delivery="product", require_schema_metadata=True)
    assert first.task_id == second.task_id
    with pytest.raises(CentralConnectionError, match="idempotency_conflict"):
        client.submit_worker_precheck(claim, "456", "fixture", delivery="product", require_schema_metadata=True)
    with pytest.raises(CentralConnectionError, match="invalid_configuration"):
        client.submit_worker_precheck(claim, "123", "fixture", delivery="central")


def test_direct_submission_preserves_explicit_shop(tmp_path):
    settings = Settings(_env_file=None, category_cache_file=tmp_path / "cache.sqlite3")
    client = DirectPrecheckClient(settings)
    shop_id = uuid4()
    ticket = client.submit_worker_precheck({"product_id": "lookup:fixture", "revision": 1, "attempts": 1},
        "0", "fixture", delivery="product", operation="search", shop_id=shop_id)
    assert ticket.task_id
