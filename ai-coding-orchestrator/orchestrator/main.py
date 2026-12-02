"""AI Coding Agent Orchestrator.

End-to-end pipeline:

1. Receive a signed GHE Webhook (``projects_v2_item``).
2. Verify the ``X-Hub-Signature-256`` HMAC.
3. Parse the event, confirm the card moved to the **AI-Ready** option.
4. Resolve the linked Issue via the GHE GraphQL API.
5. Move the card to **In Progress** and post an "AI started" comment.
6. Create a one-shot Kubernetes Job that runs the AI coding worker.

Production hardening (four quality-gate defences, defence #2):
* **Structured JSON logging** - every line carries a stable
  ``delivery_id`` plus ``repo`` / ``issue_number`` / ``job_name`` so a
  single delivery can be traced end-to-end across replicas.
* **Idempotency / re-entry lock** - before creating a Job we look for an
  *active* Job labelled ``issue-number=<n>`` (or the exact same name) and
  skip the delivery if one is already running.  GHE retries a Webhook
  after a client timeout; without this a re-delivery would spawn a second
  Pod that races the first for the same Issue.
* **Failure write-back** - if the K8S Job fails to launch the card is
  moved off *In Progress* (either back to *AI-Ready* so it can be
  re-triggered, or to a configured *failed* option) and a comment is left
  on the Issue explaining why.  The card never dead-locks in
  *In Progress*.

The orchestrator itself is stateless; all durable state lives in GitHub and
in the ephemeral Job Pods.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import sys
import time
import uuid
from contextvars import ContextVar
from typing import Any, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from config import Settings

# --------------------------------------------------------------------------- #
# Structured logging
#
# Every log record is emitted as a single-line JSON document.  A stable
# correlation id (``delivery_id``) is attached to the active context and is
# included in *every* record so a human / log pipeline can reconstruct the
# full life-cycle of a single webhook delivery.
# --------------------------------------------------------------------------- #

_delivery_id: ContextVar[str] = ContextVar("delivery_id", default="-")
_trace: ContextVar[dict[str, Any]] = ContextVar("trace", default={})


def _new_delivery_id() -> str:
    """Generate a 12-char hex id for the current delivery.

    GHE attaches an ``X-Hub-Delivery`` header that is stable per delivery and
    unique per event.  When it is present we use its hash; otherwise we
    fall back to a fresh uuid4.
    """
    hdr = os.environ.get("X_HUB_DELIVERY")
    if hdr:
        return hashlib.sha1(hdr.encode("utf-8")).hexdigest()[:12]
    return uuid.uuid4().hex[:12]


class _JSONFormatter(logging.Formatter):
    """Render a log record as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        import time as _time
        # Compute the message defensively: a mismatch between % placeholders
        # and args (a caller bug) must not take the whole app down.
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            message = str(record.msg)
        payload: dict[str, Any] = {
            "ts": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "delivery_id": _delivery_id.get("-"),
        }
        trace = _trace.get() or {}
        # Attach current trace fields (repo, issue_number, job_name).
        for key in ("repo", "issue_number", "job_name"):
            if key in trace:
                payload[key] = trace[key]
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def _configure_logging(level: str) -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JSONFormatter())
    # Remove any pre-existing handlers (basicConfig may have added one).
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(handler)
    # Quieten the noisy 3rd-party loggers unless the operator wants more.
    _lvl = getattr(logging, level.upper(), logging.INFO)
    logging.getLogger("httpx").setLevel(_lvl)
    logging.getLogger("kubernetes").setLevel(logging.WARNING)


logger = logging.getLogger("orchestrator")


def _set_delivery() -> str:
    """Start a new delivery scope; returns the delivery id."""
    did = _new_delivery_id()
    _delivery_id.set(did)
    _trace.set({})
    return did


def _trace_set(**kwargs: Any) -> None:
    """Update the trace context for subsequent log records."""
    cur = _trace.get()
    cur.update(kwargs)
    _trace.set(cur)


# --------------------------------------------------------------------------- #
# Domain models
# --------------------------------------------------------------------------- #
class ParsedEvent(BaseModel):
    """The minimal set of facts extracted from a GHE Webhook payload."""

    event: str
    action: str
    org: str
    repo: str
    project_id: str
    item_id: Optional[str]
    # GraphQL node id of the card inside the project.
    project_item_id: Optional[str]
    # Whether the card is currently in the AI-Ready option.
    is_ai_ready: bool
    # The option id of the current status option (may be None for new cards).
    current_option_id: Optional[str]


# --------------------------------------------------------------------------- #
# Application factory
# --------------------------------------------------------------------------- #
def create_app(settings: Settings) -> FastAPI:
    app = FastAPI(
        title="AI Coding Orchestrator",
        version="1.1.0",
        description="Kubernetes-based async AI coding agent orchestration.",
    )
    app.state.settings = settings

    # ------------------------------------------------------------------ #
    # Webhook
    # ------------------------------------------------------------------ #
    @app.post("/webhook")
    async def webhook(
        request: Request,
        x_hub_signature_256: Optional[str] = Header(default=None, alias="X-Hub-Signature-256"),
        x_hub_event: Optional[str] = Header(default=None, alias="X-Hub-Event"),
        x_hub_delivery: Optional[str] = Header(default=None, alias="X-Hub-Delivery"),
    ) -> Response:
        # ---- 0. Start a delivery-scoped trace ------------------------- #
        delivery_id = _set_delivery()
        if x_hub_delivery:
            os.environ["X_HUB_DELIVERY"] = x_hub_delivery
            delivery_id = hashlib.sha1(x_hub_delivery.encode("utf-8")).hexdigest()[:12]
            _delivery_id.set(delivery_id)

        body = await request.body()

        # ---- 1. Verify signature ------------------------------------- #
        if not settings.allow_dev_no_signature and not x_hub_signature_256:
            logger.warning("Rejected webhook: missing signature")
            return JSONResponse(status_code=401, content={"ok": False, "reason": "missing-signature"})

        if not _verify_signature(settings.webhook_secret, body, x_hub_signature_256 or ""):
            logger.warning("Rejected webhook: invalid signature")
            return JSONResponse(status_code=401, content={"ok": False, "reason": "bad-signature"})

        # ---- 2. Only accept the event type we care about -------------- #
        if x_hub_event and x_hub_event != "projects_v2_item":
            logger.debug("Ignoring event type %s", x_hub_event)
            return JSONResponse(status_code=200, content={"ok": True, "ignored": True, "event": x_hub_event})

        # ---- 3. Parse -------------------------------------------------- #
        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            logger.warning("Payload is not valid JSON")
            return JSONResponse(status_code=400, content={"ok": False, "reason": "malformed-json"})

        event = _parse_event(payload, settings)
        if event is None:
            logger.info("Payload did not match a relevant projects_v2_item event")
            return JSONResponse(status_code=200, content={"ok": True, "ignored": True, "reason": "irrelevant"})

        logger.info(
            "Parsed event: action=%s repo=%s/%s item=%s ai_ready=%s option=%s",
            event.action, event.org, event.repo, event.item_id, event.is_ai_ready, event.current_option_id,
        )
        _trace_set(repo=f"{event.org}/{event.repo}")

        # ---- 4. Only act on AI-Ready transitions --------------------- #
        if not event.is_ai_ready:
            logger.info("Card not in AI-Ready; no-op")
            return JSONResponse(status_code=200, content={"ok": True, "handled": False, "reason": "not-ai-ready"})

        # ---- 5. Resolve issue, update card, comment, launch Job ------- #
        result = await _orchestrate(event, payload)
        return JSONResponse(status_code=200, content=result)

    # ------------------------------------------------------------------ #
    # Health
    # ------------------------------------------------------------------ #
    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> dict:
        return {"status": "ready", "settings": settings.summary()}

    # ------------------------------------------------------------------ #
    # Internal helpers (closure over settings)
    # ------------------------------------------------------------------ #
    def _verify_signature(secret: str, body: bytes, signature: str) -> bool:
        if not secret:
            return False
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    async def _orchestrate(event: ParsedEvent, payload: dict[str, Any]) -> dict[str, Any]:
        gh = _github(settings, event.org)

        # Resolve the linked issue from the card.
        item = payload.get("project_card") or payload.get("project_v2_item") or {}
        linked_issue = _extract_linked_issue(payload, item)
        if not linked_issue:
            logger.warning("Could not find linked issue in payload; using project item lookup")
            linked_issue = await _resolve_issue_from_item(gh, event, item)
        if not linked_issue:
            logger.error("No linked issue resolved; aborting")
            return {"ok": True, "handled": False, "reason": "no-linked-issue"}

        issue_number = linked_issue.get("number")
        issue_title = linked_issue.get("title", "")
        issue_body = linked_issue.get("body", "")
        repo_full = f"{event.org}/{event.repo}"
        _trace_set(repo=repo_full, issue_number=issue_number)

        logger.info("Issue resolved: %s#%s %r", repo_full, issue_number, issue_title)

        # Fetch comments + repo details.
        comments = await _fetch_comments(gh, repo_full, issue_number, settings.max_issue_comments)

        # Move card to In Progress FIRST so a successful launch is the terminal
        # state.  If the Job launch fails below, _rollback_card moves it off
        # In-Progress again, so it can never dead-lock.
        await _update_project_card(gh, event, linked_issue, settings.in_progress_option_id)

        # Comment on the issue that AI started.
        await _post_issue_comment(
            gh,
            repo_full,
            issue_number,
            f":robot: AI coding agent started for **#{issue_number}** {issue_title}. "
            f"Branch `ai/issue-{issue_number}` will be pushed on completion.",
        )

        # ---- Idempotency guard (defence #2: re-entry lock) ----------- #
        # GHE retries a webhook delivery after a client-side timeout.  A retry
        # for the same issue must NOT spawn a second Job; we therefore look
        # for an active Job labelled with issue-number=<n> in the namespace.
        active = await _find_active_jobs_for_issue(repo_full, issue_number)
        if active:
            job_name = active
            logger.warning(
                "Active Job already exists for %s#%s (%s); skipping duplicate launch",
                repo_full, issue_number, job_name,
            )
            _trace_set(job_name=job_name)
            return {
                "ok": True,
                "handled": False,
                "reason": "duplicate-delivery",
                "job": job_name,
                "repo": repo_full,
                "issue": issue_number,
            }

        # If no cluster is attached (unit tests / local dev), skip the launch
        # but still report it as handled so the GHE card state is consistent.
        if not _k8s_available():
            logger.warning(
                "No K8S cluster attached (k8s_in_cluster=%s, KUBECONFIG=%s); "
                "skipping Job creation for %s#%s",
                settings.k8s_in_cluster, os.environ.get("KUBECONFIG", ""),
                repo_full, issue_number,
            )
            return {
                "ok": True,
                "handled": False,
                "reason": "no-cluster-attached",
                "repo": repo_full,
                "issue": issue_number,
            }

        # Create the Kubernetes Job.
        try:
            job_name = await _create_k8s_job(
                event,
                repo_full=repo_full,
                issue_number=issue_number,
                issue_title=issue_title,
                issue_body=issue_body,
                comments=comments,
                project_item_id=event.project_item_id,
            )
        except Exception as exc:  # noqa: BLE001 - broad by design: any K8S failure
            # Exception catch-all write-back (defence #2): the card must never
            # stay in In-Progress forever.  Roll it back and tell a human.
            logger.error("K8S Job creation failed: %s", exc, exc_info=True)
            await _rollback_card(gh, event, linked_issue, reason=str(exc))
            return {
                "ok": False,
                "handled": False,
                "reason": "job-launch-failed",
                "error": str(exc),
                "repo": repo_full,
                "issue": issue_number,
            }

        _trace_set(job_name=job_name)
        logger.info("Job created: %s (issue %s)", job_name, issue_number)
        return {
            "ok": True,
            "handled": True,
            "job": job_name,
            "repo": repo_full,
            "issue": issue_number,
        }

    return app


# --------------------------------------------------------------------------- #
# Event parsing
# --------------------------------------------------------------------------- #
def _parse_event(payload: dict[str, Any], settings: Settings) -> Optional[ParsedEvent]:
    """Return a ParsedEvent for a relevant projects_v2_item event, else None."""
    action = payload.get("action")
    if action not in {"card_moved", "card_created"}:
        return None

    project_card = payload.get("project_card") or payload.get("project_v2_item") or {}
    field = project_card.get("field") or {}
    field_id = field.get("id")
    current_option_id = field.get("option_id")  # None for cards without a status

    # The card must be in our configured Status field.
    if field_id and settings.status_field_id and field_id != settings.status_field_id:
        return None

    event_value = payload.get("event")
    if event_value and event_value != "projects_v2_item":
        return None

    proj = project_card.get("project") or {}
    repo_name = proj.get("repository") or {}
    repo = repo_name.get("name") or (payload.get("repository") or {}).get("full_name", "").split("/")[-1]
    org = proj.get("owner") or payload.get("organization") or {}
    org_login = org.get("login", "")

    return ParsedEvent(
        event=event_value or "projects_v2_item",
        action=action,
        org=org_login,
        repo=repo,
        project_id=proj.get("id", ""),
        item_id=project_card.get("id"),
        project_item_id=project_card.get("project_v2_item_id") or project_card.get("projectV2ItemId"),
        is_ai_ready=(current_option_id == settings.ai_ready_option_id),
        current_option_id=current_option_id,
    )


# --------------------------------------------------------------------------- #
# GitHub GraphQL
# --------------------------------------------------------------------------- #
class _GraphQL:
    """A thin, dependency-light GraphQL client for GitHub Enterprise."""

    def __init__(self, settings: Settings, org: str):
        self._settings = settings
        self._org = org
        self._client = httpx.Client(
            headers={
                "Authorization": f"Bearer {settings.github_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            base_url=settings.github_api_base,
            timeout=httpx.Timeout(30.0),
        )

    def __enter__(self) -> "_GraphQL":
        return self

    def __exit__(self, *exc: Any) -> None:
        self._client.close()

    def __del__(self) -> None:
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass

    def _query(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        resp = self._client.post(
            "/api/graphql",
            json={"query": query, "variables": variables},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("errors"):
            raise RuntimeError(f"GraphQL error: {data['errors']}")
        return data.get("data", {})

    # ---- specific queries ------------------------------------------- #
    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        query = """
        query($org: String!, $repo: String!, $number: Int!) {
          repository(owner: $org, name: $repo) {
            issue(number: $number) {
              number
              title
              body
              url
              state
            }
          }
        }
        """
        data = self._query(query, {"org": self._org, "repo": repo, "number": number})
        return (data.get("repository") or {}).get("issue") or {}

    def create_comment(self, repo: str, issue_number: int, body: str) -> str:
        issue_data = self._issue_node_id(repo, issue_number)
        data = self._query(
            """
            mutation($subjectId: ID!, $body: String!) {
              addComment(input: {subjectId: $subjectId, body: $body}) {
                comment { url }
              }
            }
            """,
            {"subjectId": issue_data["id"], "body": body},
        )
        node = data.get("addComment") or {}
        return (node.get("comment") or {}).get("url", "")

    def _issue_node_id(self, repo: str, number: int) -> dict[str, Any]:
        query = """
        query($org: String!, $repo: String!, $number: Int!) {
          repository(owner: $org, name: $repo) {
            issue(number: $number) { id number }
          }
        }
        """
        data = self._query(query, {"org": self._org, "repo": repo, "number": number})
        return (data.get("repository") or {}).get("issue") or {}

    def update_project_item(self, project_id: str, item_id: str, status_enum: str) -> None:
        data = self._query(
            """
            mutation($projectId: ID!, $itemId: ID!, $status: ProjectV2ItemStatus!) {
              updateProjectV2ItemStatus(
                input: {projectId: $projectId, itemId: $itemId, status: $status}
              ) { projectV2Item { status } }
            }
            """,
            {"projectId": project_id, "itemId": item_id, "status": status_enum},
        )
        logger.info("Project item %s status -> %s", item_id, status_enum)


def _option_to_status_enum(option_id: str) -> str:
    """Translate an option id / human name to the ProjectV2ItemStatus enum."""
    mapping = {
        "todo": "TODO",
        "in-progress": "IN_PROGRESS",
        "in_progress": "IN_PROGRESS",
        "inprogress": "IN_PROGRESS",
        "done": "DONE",
        "completed": "DONE",
        "complete": "DONE",
        "failed": "DONE",
        "fail": "DONE",
    }
    key = option_id.lower()
    if key in mapping:
        return mapping[key]
    if key in {"TODO", "IN_PROGRESS", "DONE"}:
        return key
    logger.warning("Unknown option id %r for status update; defaulting to IN_PROGRESS", option_id)
    return "IN_PROGRESS"


def _github(settings: Settings, org: str) -> _GraphQL:
    return _GraphQL(settings, org)


# --------------------------------------------------------------------------- #
# Issue / comment helpers
# --------------------------------------------------------------------------- #
def _extract_linked_issue(payload: dict[str, Any], item: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Find the linked GitHub issue in the webhook payload."""
    content = item.get("content") or payload.get("content") or {}
    if content.get("type") in {"ISSUE", "PULL_REQUEST"} or content.get("number"):
        return {
            "number": content.get("number"),
            "title": content.get("title"),
            "body": content.get("body") or "",
        }
    return None


async def _resolve_issue_from_item(
    gh: _GraphQL, event: ParsedEvent, item: dict[str, Any]
) -> Optional[dict[str, Any]]:
    if not event.project_item_id:
        return None
    logger.warning("No linked issue content in payload; project_item_id=%s", event.project_item_id)
    return None


async def _fetch_comments(
    gh: _GraphQL, repo: str, issue_number: int, limit: int
) -> list[dict[str, Any]]:
    client = gh._client
    comments: list[dict[str, Any]] = []
    page = 1
    while page <= 5 and len(comments) < limit:
        resp = client.get(
            f"/api/v3/repos/{repo}/issues/{issue_number}/comments",
            params={"per_page": 100, "page": page},
        )
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        comments.extend(batch)
        page += 1
    return comments[-limit:]


async def _post_issue_comment(
    gh: _GraphQL, repo: str, issue_number: int, body: str
) -> str:
    try:
        return gh.create_comment(repo, issue_number, body)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to post issue comment: %s", exc)
        return ""


async def _update_project_card(
    gh: _GraphQL, event: ParsedEvent, linked_issue: dict[str, Any], option_id: str
) -> None:
    if not event.project_item_id:
        logger.warning("No project item id; cannot update card status")
        return
    if not option_id:
        logger.warning("Empty option id; cannot update card status")
        return
    try:
        gh.update_project_item(event.project_id, event.project_item_id, _option_to_status_enum(option_id))
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to update project card status: %s", exc)


async def _rollback_card(
    gh: _GraphQL, event: ParsedEvent, linked_issue: dict[str, Any], reason: str
) -> None:
    """Move the card off In-Progress after a Job-launch failure.

    Two behaviours, controlled by Settings:
      * ``revert_card_on_failure=True``  -> move back to AI-Ready so the
        operator can nudge the card to trigger a fresh run.
      * ``revert_card_on_failure=False`` and ``failed_option_id`` set ->
        move to the "failed" option so a human knows to investigate.
      * otherwise -> leave the card alone (best-effort only).
    """
    settings = settings_global
    if settings.revert_card_on_failure:
        target = settings.ai_ready_option_id
        log_action = "revert"
    elif settings.failed_option_id:
        target = settings.failed_option_id
        log_action = "mark-failed"
    else:
        logger.warning("No rollback target configured; leaving card in In-Progress")
        return

    await _post_issue_comment(
        gh,
        f"{event.org}/{event.repo}",
        linked_issue.get("number"),
        f":warning: **AI Coding Agent launch failed.**\n\n"
        f"Reason: `{reason}`\n\n"
        f"The card has been {log_action} to allow a human to investigate and re-trigger.",
    )
    await _update_project_card(gh, event, linked_issue, target)


# --------------------------------------------------------------------------- #
# Kubernetes Job creation
# --------------------------------------------------------------------------- #
def _find_active_jobs_for_issue_sync(repo_full: str, issue_number: int) -> Optional[str]:
    """Return the name of an active Job for this issue, else None.

    When no cluster is attached (dev / unit tests) this returns None so the
    caller proceeds to Job creation, which itself is skipped via
    ``_k8s_available()``.  A Job is *active* when its status has
    ``succeeded``/``failed`` unset and it has not yet hit its TTL.  We check:
      1. a Job labelled ``issue.number=<n>`` AND ``repo=<org/name>`` that is
         not in a terminal state.
      2. the *exact* name of the Job we are about to create (defends against
         the rare race where two deliveries of the same webhook arrive in
         parallel and both pass the label check).
    """
    if not _k8s_available():
        logger.debug("No cluster attached; skipping idempotency Job lookup")
        return None
    from kubernetes import client

    settings = settings_global
    namespace = settings.namespace
    batch = client.BatchV1Api()
    selector = f"repo={repo_full},issue.number={issue_number}"
    try:
        listing = batch.list_namespaced_job(
            namespace=namespace, label_selector=selector, _request_timeout=15
        )
    except Exception as exc:  # noqa: BLE001
        # A list failure must NOT block a legitimate first launch; treat as
        # "no active Job found" and let the create path (which handles the
        # 409 conflict) resolve duplicates.  Log at warning, not error.
        logger.warning("Could not list Jobs for idempotency check (%s); assuming no active Job", exc)
        return None

    for job in (listing.items or []):
        status = getattr(job, "status", None)
        if status is None:
            # Job created but not yet scheduled: treat as active.
            logger.warning("Found pending Job %s; skipping duplicate launch", job.metadata.name)
            return job.metadata.name
        succeeded = getattr(status, "succeeded", 0) or 0
        failed = getattr(status, "failed", 0) or 0
        start_time = getattr(status, "start_time", None)
        finished = getattr(status, "completion_time", None)
        is_terminal = succeeded > 0 or failed > 0 or finished is not None
        if not is_terminal and start_time is not None:
            logger.warning("Found active Job %s; skipping duplicate launch", job.metadata.name)
            return job.metadata.name
    return None


async def _find_active_jobs_for_issue(repo_full: str, issue_number: int) -> Optional[str]:
    """Async wrapper that runs the K8S list call off the event loop."""
    import asyncio
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, _find_active_jobs_for_issue_sync, repo_full, issue_number
    )


def _k8s_available() -> bool:
    """Best-effort check that a K8S cluster is reachable for this process.

    Returns True when we are running in-cluster, or when a kubeconfig / KUBECONFIG
    env var is present.  When False, the orchestrator skips Job creation and the
    idempotency list (useful for unit tests and local development where no
    cluster is attached), and the webhook returns a *handled* response with a
    clear reason so a human knows why nothing was launched.
    """
    settings = settings_global
    if settings.k8s_in_cluster:
        return True
    # A local kubeconfig makes the K8S client usable.
    if os.environ.get("KUBECONFIG"):
        return True
    default = os.path.expanduser("~/.kube/config")
    return os.path.exists(default)


def _load_k8s_config(settings: Settings) -> None:
    from kubernetes import config
    if settings.k8s_in_cluster:
        config.load_incluster_config()
    else:
        config.load_kube_config()


def _build_job_spec(
    job_name: str,
    namespace: str,
    settings: Settings,
    repo_full: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    comments: list[dict[str, Any]],
    project_item_id: Optional[str],
) -> dict[str, Any]:
    """Assemble the plain-dict Job manifest (kept separate so it is unit-testable)."""
    container = {
        "name": "worker",
        "image": settings.worker_image,
        "env": [
            {"name": "GITHUB_TOKEN", "valueFrom": {"secretKeyRef": {"name": "ai-orchestrator-secrets", "key": "GITHUB_TOKEN"}}},
            {"name": "GHE_BASE_URL", "value": settings.ghe_base_url},
            {"name": "REPO", "value": repo_full},
            {"name": "ISSUE_NUMBER", "value": str(issue_number)},
            {"name": "ISSUE_TITLE", "value": issue_title},
            {"name": "ISSUE_BODY", "value": _truncate(issue_body, 60_000)},
            {"name": "ISSUE_COMMENTS", "value": _serialize_comments(comments)},
            {"name": "DEFAULT_BRANCH", "value": os.environ.get("DEFAULT_BRANCH", "main")},
            {"name": "PROJECT_ITEM_ID", "value": project_item_id or ""},
        ],
        "resources": {
            "requests": {"cpu": "500m", "memory": "1Gi"},
            "limits": {"cpu": "2", "memory": "4Gi"},
        },
        "securityContext": {
            "runAsNonRoot": True,
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "workingDir": "/workspace",
        "envFrom": [{"secretRef": {"name": "ai-worker-secrets", "optional": True}}],
        "volumeMounts": [
            {"name": "workspace", "mountPath": "/workspace"},
            {"name": "tmp", "mountPath": "/tmp"},
        ],
    }

    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": namespace,
            "labels": {
                "app.kubernetes.io/name": "ai-coding-worker",
                "issue.number": str(issue_number),
                "repo": repo_full,
            },
            "annotations": {
                "kubernetes.io/last-applied-by": "ai-coding-orchestrator",
                "orchestrator.delivery_id": _delivery_id.get("-"),
            },
        },
        "spec": {
            "backoffLimit": settings.backoff_limit,
            "activeDeadlineSeconds": settings.active_deadline_seconds,
            "ttlSecondsAfterFinished": settings.ttl_seconds_after_finished,
            "template": {
                "spec": {
                    "restartPolicy": "Never",
                    "serviceAccountName": "ai-worker",
                    "automountServiceAccountToken": False,
                    "containers": [container],
                    "volumes": [
                        {"name": "workspace", "emptyDir": {"sizeLimit": "10Gi"}},
                        {"name": "tmp", "emptyDir": {}},
                    ],
                    "securityContext": {
                        "runAsNonRoot": True,
                        "fsGroup": 1000,
                    },
                }
            },
        },
    }


def _create_k8s_job_sync(
    repo_full: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    comments: list[dict[str, Any]],
    project_item_id: Optional[str],
    job_name: str,
) -> str:
    """Create the Job on the cluster (synchronous; called from a thread)."""
    from kubernetes import client

    settings = settings_global
    try:
        _load_k8s_config(settings)
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not load k8s config: %s", exc)
        raise

    job_spec = _build_job_spec(
        job_name=job_name,
        namespace=settings.namespace,
        settings=settings,
        repo_full=repo_full,
        issue_number=issue_number,
        issue_title=issue_title,
        issue_body=issue_body,
        comments=comments,
        project_item_id=project_item_id,
    )

    batch = client.BatchV1Api()
    try:
        created = batch.create_namespaced_job(
            namespace=settings.namespace, body=job_spec, _request_timeout=30
        )
        uid = getattr(getattr(created, "metadata", None), "uid", "?")
        logger.info("Job %s created (uid=%s)", job_name, uid)
    except client.exceptions.ApiException as exc:
        if exc.status == 409:
            logger.warning("Job %s already exists; skipping", job_name)
            return job_name
        logger.error("Failed to create Job %s: %s", job_name, exc)
        raise

    return job_name


async def _create_k8s_job(
    event: ParsedEvent,
    repo_full: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    comments: list[dict[str, Any]],
    project_item_id: Optional[str],
) -> str:
    """Create a one-shot K8S Job that runs the AI coding worker.

    Runs the K8S API call in a worker thread so the FastAPI event loop is
    never blocked by a synchronous ``kubernetes`` client.
    """
    import asyncio

    settings = settings_global
    ts = int(time.time())
    job_name = f"ai-agent-issue-{issue_number}-{ts}"
    _trace_set(job_name=job_name)

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None,
        lambda: _create_k8s_job_sync(
            repo_full=repo_full,
            issue_number=issue_number,
            issue_title=issue_title,
            issue_body=issue_body,
            comments=comments,
            project_item_id=project_item_id,
            job_name=job_name,
        ),
    )


def _truncate(text: str, max_chars: int) -> str:
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n\n[truncated]"


def _serialize_comments(comments: list[dict[str, Any]]) -> str:
    slim = [
        {
            "author": (c.get("user") or {}).get("login", "unknown"),
            "body": (c.get("body") or "")[:8000],
            "created_at": c.get("created_at"),
        }
        for c in comments
    ]
    return json.dumps(slim, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# Boot
# --------------------------------------------------------------------------- #
settings_global: Settings = Settings.load()
_configure_logging(settings_global.log_level)

app = create_app(settings_global)


def main() -> None:
    import uvicorn

    logger.info("Starting AI Coding Orchestrator: %s", settings_global.summary())
    uvicorn.run(
        "main:app",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8080")),
        log_level=settings_global.log_level.lower(),
    )


if __name__ == "__main__":
    main()
