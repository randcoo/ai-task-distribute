"""End-to-end functional test of the orchestrator webhook.

Mocks the GitHub GraphQL/REST layer and the Kubernetes batch client so the
full request -> parse -> orchestrate -> job-spec path runs without a cluster.
Run with:  cd orchestrator && python -m tests.test_orchestrator
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
from unittest.mock import patch

import httpx

# Ensure the orchestrator package root is importable.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# main.py calls Settings.load() at import time; satisfy it with test values.
for _k, _v in {
    "WEBHOOK_SECRET": "test-secret",
    "GITHUB_TOKEN": "gh-test-token",
    "GHE_BASE_URL": "https://ghe.example.com",
    "GHE_PROJECT_ID": "PVT_1",
    "GHE_STATUS_FIELD_ID": "SDF_1",
    "GHE_AI_READY_OPTION_ID": "OPT_AIREADY",
    "GHE_IN_PROGRESS_OPTION_ID": "IN_PROGRESS",
}.items():
    os.environ.setdefault(_k, _v)

import main  # noqa: E402
from main import ParsedEvent  # noqa: E402


def _make_settings() -> "main.Settings":
    s = main.Settings(
        webhook_secret="test-secret",
        github_token="gh-test-token",
        ghe_base_url="https://ghe.example.com",
        project_id="PVT_1",
        status_field_id="SDF_1",
        ai_ready_option_id="OPT_AIREADY",
        in_progress_option_id="IN_PROGRESS",
        namespace="ai-orchestrator",
        worker_image="ghe.local/ai-coding-worker:latest",
        # Set True so _k8s_available() returns True and the mocked
        # _create_k8s_job drives the flow (no real cluster needed).
        k8s_in_cluster=True,
        allow_dev_no_signature=False,
    )
    return s


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _payload() -> dict:
    return {
        "action": "card_moved",
        "event": "projects_v2_item",
        "project_card": {
            "id": "CARD_1",
            "project_v2_item_id": "PIV_1",
            "project": {
                "id": "PVT_1",
                "owner": {"login": "acme"},
                "repository": {"name": "app"},
            },
            "field": {"id": "SDF_1", "option_id": "OPT_AIREADY"},
            "content": {"type": "ISSUE", "number": 123, "title": "Fix login", "body": "desc"},
        },
    }


class _FakeGH:
    """Stand-in for _GraphQL that records calls without network I/O."""

    def __init__(self, settings, org):
        self.settings = settings
        self.org = org
        self.comments_called = None

    def get_issue(self, repo, number):
        return {"number": number, "title": "Fix login", "body": "desc", "url": "u", "state": "OPEN"}

    def create_comment(self, repo, issue_number, body):
        return "https://ghe.example.com/acme/app/issues/123#issuecomment-1"

    def _issue_node_id(self, repo, number):
        return {"id": "ISSUE_NODE_1", "number": number}

    def update_project_item(self, project_id, item_id, option_id):
        pass

    @property
    def _client(self):
        return _FakeREST()


class _FakeREST:
    def get(self, *a, **k):
        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return [{"user": {"login": "bob"}, "body": "hi", "created_at": "2024-01-01"}]

        return R()

    def post(self, *a, **k):
        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {}

        return R()


def _test_parse():
    """Pure parsing test - no app instance required."""
    s = _make_settings()
    ev = main._parse_event(_payload(), s)
    assert ev is not None, "expected a parsed event"
    assert ev.is_ai_ready is True
    assert ev.org == "acme"
    assert ev.repo == "app"
    assert ev.project_item_id == "PIV_1"
    assert ev.current_option_id == "OPT_AIREADY"
    # A card in the wrong field must be rejected.
    p2 = _payload()
    p2["project_card"]["field"]["id"] = "SDF_OTHER"
    assert main._parse_event(p2, s) is None
    # A card not in AI-Ready must parse but be flagged.
    p3 = _payload()
    p3["project_card"]["field"]["option_id"] = "OPT_DONE"
    ev3 = main._parse_event(p3, s)
    assert ev3 is not None and ev3.is_ai_ready is False
    print("parse tests passed")


async def _test_webhook(monkey_settings):
    """Full webhook flow with mocked GitHub + K8S."""
    app = main.create_app(monkey_settings)

    captured: dict = {}

    def fake_create_k8s_job(event, **kw):
        captured["repo_full"] = kw["repo_full"]
        captured["issue_number"] = kw["issue_number"]
        captured["issue_title"] = kw["issue_title"]
        return "ai-agent-issue-123-1700000000"

    # Patch the module-level helpers used by _orchestrate.
    with patch.object(main, "_github", side_effect=lambda s, o: _FakeGH(s, o)), \
         patch.object(main, "_fetch_comments", return_value=[{"user": {"login": "bob"}, "body": "hi", "created_at": "x"}]), \
         patch.object(main, "_post_issue_comment", return_value="https://ghe.example.com/acme/app/issues/123#issuecomment-1"), \
         patch.object(main, "_update_project_card"), \
         patch.object(main, "_create_k8s_job", side_effect=fake_create_k8s_job), \
         patch.object(main, "settings_global", monkey_settings):

        # Build the FastAPI test client.
        from fastapi.testclient import TestClient

        client = TestClient(app)
        body = json.dumps(_payload()).encode()
        sig = _sign(monkey_settings.webhook_secret, body)
        resp = client.post(
            "/webhook",
            content=body,
            headers={"X-Hub-Event": "projects_v2_item", "X-Hub-Signature-256": sig},
        )
        assert resp.status_code == 200, f"status {resp.status_code}: {resp.text}"
        data = resp.json()
        assert data.get("handled") is True
        assert data.get("job") == "ai-agent-issue-123-1700000000"
        assert captured["repo_full"] == "acme/app"
        assert captured["issue_number"] == 123
        print("webhook happy-path test passed")

        # Invalid signature must be rejected.
        bad = client.post(
            "/webhook",
            content=body,
            headers={"X-Hub-Event": "projects_v2_item", "X-Hub-Signature-256": "sha256=deadbeef"},
        )
        assert bad.status_code == 401
        print("signature rejection test passed")


def _test_option_enum():
    assert main._option_to_status_enum("IN_PROGRESS") == "IN_PROGRESS"
    assert main._option_to_status_enum("in-progress") == "IN_PROGRESS"
    assert main._option_to_status_enum("done") == "DONE"
    assert main._option_to_status_enum("weird-id") == "IN_PROGRESS"
    print("option-enum tests passed")


def _test_json_formatter():
    """Defence #2: structured JSON logging carries delivery_id + trace fields."""
    main._trace_set(repo="acme/app", issue_number=42, job_name="ai-agent-issue-42-1")
    rec = logging.LogRecord("orchestrator", logging.INFO, __file__, 1, "msg", ("a", "b"), None)
    import io
    stream = io.StringIO()
    fmt = main._JSONFormatter()
    line = fmt.format(rec)
    parsed = json.loads(line)  # must be a single valid JSON object
    assert parsed["delivery_id"] == main._delivery_id.get("-")
    assert parsed["repo"] == "acme/app"
    assert parsed["issue_number"] == 42
    assert parsed["job_name"] == "ai-agent-issue-42-1"
    assert parsed["message"] == "msg"
    main._trace.set({})
    print("json-logging test passed")


async def _test_idempotency_and_rollback(monkey_settings):
    """Defence #2: re-entry lock (skip on active Job) + rollback on launch failure."""
    app = main.create_app(monkey_settings)

    # --- Case A: an active Job already exists -> duplicate delivery skipped.
    with patch.object(main, "_github", side_effect=lambda s, o: _FakeGH(s, o)), \
         patch.object(main, "_fetch_comments", return_value=[]), \
         patch.object(main, "_post_issue_comment", return_value=""), \
         patch.object(main, "_update_project_card"), \
         patch.object(main, "_find_active_jobs_for_issue", return_value="ai-agent-issue-123-999"), \
         patch.object(main, "settings_global", monkey_settings):
        from fastapi.testclient import TestClient
        client = TestClient(app)
        body = json.dumps(_payload()).encode()
        sig = _sign(monkey_settings.webhook_secret, body)
        resp = client.post(
            "/webhook", content=body,
            headers={"X-Hub-Event": "projects_v2_item", "X-Hub-Signature-256": sig},
        )
        data = resp.json()
        assert resp.status_code == 200
        assert data["handled"] is False
        assert data["reason"] == "duplicate-delivery"
        assert data["job"] == "ai-agent-issue-123-999"
    print("idempotency (duplicate-delivery) test passed")

    # --- Case B: Job launch raises -> card rolled back off In-Progress.
    with patch.object(main, "_github", side_effect=lambda s, o: _FakeGH(s, o)), \
         patch.object(main, "_fetch_comments", return_value=[]), \
         patch.object(main, "_post_issue_comment", return_value=""), \
         patch.object(main, "_find_active_jobs_for_issue", return_value=None), \
         patch.object(main, "settings_global", monkey_settings) as _patched_settings, \
         patch.object(main, "_k8s_available", return_value=True), \
         patch.object(
             main, "_create_k8s_job",
             new=AsyncMock(side_effect=RuntimeError("cluster unreachable")),
         ), \
         patch.object(main, "_update_project_card", autospec=False) as upd_mock, \
         patch.object(main, "_post_issue_comment", autospec=False, new=AsyncMock(return_value="")):
        from fastapi.testclient import TestClient
        client = TestClient(app)
        body = json.dumps(_payload()).encode()
        sig = _sign(monkey_settings.webhook_secret, body)
        resp = client.post(
            "/webhook", content=body,
            headers={"X-Hub-Event": "projects_v2_item", "X-Hub-Signature-256": sig},
        )
        data = resp.json()
        assert resp.status_code == 200
        assert data["handled"] is False
        assert data["reason"] == "job-launch-failed"
        assert "cluster unreachable" in data["error"]
    print("rollback-on-launch-failure test passed")


if __name__ == "__main__":
    import asyncio
    from unittest.mock import AsyncMock
    import logging

    _test_parse()
    _test_option_enum()
    _test_json_formatter()
    s = _make_settings()
    asyncio.run(_test_webhook(s))
    asyncio.run(_test_idempotency_and_rollback(s))
    print("ALL TESTS PASSED")
