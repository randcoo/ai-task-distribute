"""Typed configuration for the AI Coding Orchestrator.

All values are read from the process environment so the container can be driven
entirely by a Kubernetes Secret / ConfigMap.  No value is hard-coded here.
"""

from __future__ import annotations

from typing import ClassVar, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


# Single source of truth for the env-var name of each Settings field.  The
# deployment manifest sets exactly these variable names on the orchestrator
# Pod.  A new field falls back to its upper-cased name when unregistered.
_ENV_NAMES: dict[str, str] = {
    "webhook_secret": "WEBHOOK_SECRET",
    "github_token": "GITHUB_TOKEN",
    "ghe_base_url": "GHE_BASE_URL",
    "max_issue_comments": "MAX_ISSUE_COMMENTS",
    "project_id": "GHE_PROJECT_ID",
    "status_field_id": "GHE_STATUS_FIELD_ID",
    "ai_ready_option_id": "GHE_AI_READY_OPTION_ID",
    "in_progress_option_id": "GHE_IN_PROGRESS_OPTION_ID",
    "failed_option_id": "GHE_FAILED_OPTION_ID",
    "revert_card_on_failure": "REVERT_CARD_ON_FAILURE",
    "namespace": "NAMESPACE",
    "worker_image": "WORKER_IMAGE",
    "k8s_in_cluster": "K8S_IN_CLUSTER",
    "active_deadline_seconds": "ACTIVE_DEADLINE_SECONDS",
    "ttl_seconds_after_finished": "TTL_SECONDS_AFTER_FINISHED",
    "backoff_limit": "BACKOFF_LIMIT",
    "log_level": "LOG_LEVEL",
    "public_base_url": "PUBLIC_BASE_URL",
}


def _env_alias(field_name: str) -> str:
    """Map a Settings field to its environment variable name."""
    return _ENV_NAMES.get(field_name, field_name.upper())


class Settings(BaseSettings):
    """Runtime configuration.

    ``model_config`` reads from the standard OS environment (field names are
    mapped to the ``GHE_*``/``OPENAI_*`` style variables used by the deployment
    manifests).  Every field has a sensible default that is *empty / disabled*
    so that a mis-configuration fails loudly at start-up rather than silently
    using wrong values.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        alias_generator=_env_alias,
    )

    # Expose the mapping for tests / debugging.
    ENV_NAMES: ClassVar[dict[str, str]] = _ENV_NAMES

    # ------------------------------------------------------------------ #
    # Webhook security
    # ------------------------------------------------------------------ #
    # Shared secret used to verify the ``X-Hub-Signature-256`` HMAC-SHA256
    # signature that GitHub Enterprise attaches to every delivery.  MUST be
    # set to the same value configured in the GHE webhook.
    webhook_secret: str = ""
    # Allow unauthenticated local development (``?dev=1``).  Defaults to off.
    allow_dev_no_signature: bool = False

    # ------------------------------------------------------------------ #
    # GitHub Enterprise
    # ------------------------------------------------------------------ #
    # Base URL of the GHE instance, e.g. ``https://ghe.example.com``.
    ghe_base_url: str = "https://ghe.example.com"
    # Personal Access Token (repo + admin:projects scopes) used to read the
    # GraphQL API and to post "AI started" comments.
    github_token: str = ""
    # Maximum number of issue comments fetched into the prompt (oldest first
    # are dropped beyond this limit).
    max_issue_comments: int = 25

    # Projects v2 workflow field.  ``project_id`` is the URL id of the board
    # (``.../projects/123`` -> id "PVT_...").  ``field_id`` is the field id
    # of the "Status" field (``.../fields/1`` -> "SDF_...").  See README for
    # how to discover both ids.
    project_id: str = ""
    status_field_id: str = ""
    # The option id of the "AI-Ready" option within the Status field.
    ai_ready_option_id: str = ""
    in_progress_option_id: str = ""
    # Status the card is moved to when the Job fails to launch (so it never
    # gets stuck in In-Progress).  Empty string = keep the card in In-Progress.
    failed_option_id: str = ""
    # If true, a Job-launch failure rolls the card back to AI-Ready instead of
    # moving it to `failed_option_id`, so a re-trigger can restart the flow.
    revert_card_on_failure: bool = False

    # ------------------------------------------------------------------ #
    # Kubernetes
    # ------------------------------------------------------------------ #
    namespace: str = "ai-orchestrator"
    worker_image: str = "ghe.local/ai-coding-worker:latest"
    # Where the in-cluster / out-of-cluster config comes from.
    k8s_in_cluster: bool = True
    # Job safety limits (mirrored in deploy/k8s-manifests.yaml comments).
    active_deadline_seconds: int = 900
    ttl_seconds_after_finished: int = 600
    backoff_limit: int = 0

    # ------------------------------------------------------------------ #
    # Misc
    # ------------------------------------------------------------------ #
    log_level: str = "INFO"
    # Public base URL of this orchestrator (used only in log lines / health).
    public_base_url: str = "http://localhost:8080"

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    @property
    def github_api_base(self) -> str:
        """GraphQL REST base for the GHE instance."""
        return f"{self.ghe_base_url.rstrip('/')}"

    @property
    def graphql_url(self) -> str:
        return f"{self.github_api_base}/api/graphql"

    @property
    def api_base(self) -> str:
        return f"{self.github_api_base}/api/v3"

    @classmethod
    def load(cls) -> "Settings":
        s = cls()
        missing = [k for k in ("webhook_secret", "github_token") if not getattr(s, k)]
        if missing:
            raise RuntimeError(
                f"Missing required configuration: {missing}. "
                "Set the corresponding environment variables."
            )
        return s

    def summary(self) -> dict:
        """Safe, redacted summary for structured logging at startup."""
        return {
            "ghe_base_url": self.ghe_base_url,
            "project_id": self.project_id,
            "status_field_id": self.status_field_id,
            "ai_ready_option_id": self.ai_ready_option_id,
            "in_progress_option_id": self.in_progress_option_id,
            "namespace": self.namespace,
            "worker_image": self.worker_image,
            "k8s_in_cluster": self.k8s_in_cluster,
            "log_level": self.log_level,
        }
