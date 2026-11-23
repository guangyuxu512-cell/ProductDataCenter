from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security.access import require_api_access
from app.core.security.scoped_tokens import Principal
from app.main import create_application
from app.modules.ai_workflow.service import clean_reason
from app.modules.ai_workflow.store import WorkflowConfig, WorkflowConfigConflict, WorkflowStore


def test_workflow_config_is_explicit_versioned_and_durable(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite3")
    assert store.config() == WorkflowConfig()
    group = uuid4()
    saved = store.save_config(WorkflowConfig(enabled=True, manualGroupId=group, maxFailures=3))
    assert saved.version == 1 and store.config() == saved
    with pytest.raises(WorkflowConfigConflict):
        store.save_config(WorkflowConfig())
    assert store.config() == saved


def test_state_is_bounded_and_reason_does_not_keep_credentials(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite3")
    state = {"productId": "manual:12345678", "status": "pending", "updatedAt": "2026-01-01T00:00:00Z",
             "history": [{"type": "failed", "n": i} for i in range(30)]}
    with store.transaction() as db:
        store.put_locked(db, state)
    result = store.read([state["productId"]])[state["productId"]]
    assert len(result["history"]) == 20 and result["history"][0]["n"] == 10
    assert "secret" not in clean_reason("上传失败 Bearer secret https://example.test/?token=secret")


def test_read_only_or_group_restricted_token_cannot_configure_or_process(tmp_path):
    app = create_application()
    app.dependency_overrides[require_api_access] = lambda: Principal("read", frozenset({"product.read"}))
    settings = Settings(_env_file=None, ai_workflow_file=tmp_path / "workflow.sqlite3",
                        enable_group_writes=True, enable_product_writes=True)
    with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
        body = {"productId": "manual:12345678", "groupId": None, "attemptId": str(uuid4())}
        assert client.post("/api/v1/ai-workflow/claim", json=body).status_code == 403
        assert client.get("/api/v1/ai-workflow/config").status_code == 403
    app.dependency_overrides[require_api_access] = lambda: Principal(
        "scoped", frozenset({"group.read", "group.assign", "precheck.group_rules"}), frozenset({str(uuid4())}))
    with patch("app.core.security.access.get_settings", return_value=settings), TestClient(app) as client:
        assert client.get("/api/v1/ai-workflow/config").status_code == 403
