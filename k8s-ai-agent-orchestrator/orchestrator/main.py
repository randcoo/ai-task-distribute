import hashlib
import hmac
import logging
import os
import re
import time
from typing import Any, Dict, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from kubernetes import client, config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ai-orchestrator")

app = FastAPI(title="K8S AI Coding Agent Orchestrator")

# ================= 环境变量配置 =================
GHE_HOST = os.environ["GHE_HOST"]  # 例如: github.internal.com
GHE_API_BASE = f"https://{GHE_HOST}/api/v3"
GHE_GRAPHQL_URL = f"https://{GHE_HOST}/api/graphql"
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]

# Projects V2 配置
TRIGGER_STATUS_NAME = os.getenv("TRIGGER_STATUS_NAME", "AI-Ready")
PROJECT_NODE_ID = os.environ["PROJECT_NODE_ID"]
STATUS_FIELD_ID = os.environ["STATUS_FIELD_ID"]
IN_PROGRESS_OPTION_ID = os.environ["IN_PROGRESS_OPTION_ID"]
IN_REVIEW_OPTION_ID = os.getenv("IN_REVIEW_OPTION_ID", "")

# K8S Worker Job 配置
K8S_NAMESPACE = os.getenv("K8S_NAMESPACE", "ai-agents")
WORKER_IMAGE = os.environ["WORKER_IMAGE"]
WORKER_SECRET_NAME = os.getenv("WORKER_SECRET_NAME", "ai-agent-secrets")
JOB_TIMEOUT_SECONDS = int(os.getenv("JOB_TIMEOUT_SECONDS", "900"))
JOB_TTL_SECONDS = int(os.getenv("JOB_TTL_SECONDS", "600"))
VERIFY_CMD = os.getenv("VERIFY_CMD", "make verify")
MAX_RETRIES = os.getenv("MAX_RETRIES", "3")

# 初始化 K8S 客户端（支持集群内 InCluster 与本地 kubeconfig）
try:
    config.load_incluster_config()
    logger.info("Loaded in-cluster Kubernetes configuration.")
except config.ConfigException:
    config.load_kube_config()
    logger.info("Loaded local kubeconfig configuration.")

batch_v1 = client.BatchV1Api()


def verify_github_signature(payload_body: bytes, signature_header: Optional[str]) -> bool:
    if not signature_header:
        return False
    hash_object = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        msg=payload_body,
        digestmod=hashlib.sha256,
    )
    expected_signature = "sha256=" + hash_object.hexdigest()
    return hmac.compare_digest(expected_signature, signature_header)


async def ghe_graphql(query: str, variables: Dict[str, Any]) -> Dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=20.0) as http_client:
        resp = await http_client.post(
            GHE_GRAPHQL_URL,
            json={"query": query, "variables": variables},
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
        if "errors" in data:
            raise RuntimeError(f"GraphQL Error: {data['errors']}")
        return data["data"]


async def get_project_item_details(item_node_id: str) -> Dict[str, Any]:
    query = """
    query($itemId: ID!) {
      node(id: $itemId) {
        ... on ProjectV2Item {
          id
          fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue {
              name
              optionId
            }
          }
          content {
            ... on Issue {
              number
              title
              body
              url
              repository {
                nameWithOwner
              }
              comments(last: 10) {
                nodes {
                  author {
                    login
                  }
                  body
                }
              }
            }
          }
        }
      }
    }
    """
    data = await ghe_graphql(query, {"itemId": item_node_id})
    return data.get("node") or {}


async def update_project_item_status(item_node_id: str, option_id: str) -> None:
    if not option_id:
        return
    mutation = """
    mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
      updateProjectV2ItemFieldValue(
        input: {
          projectId: $projectId
          itemId: $itemId
          fieldId: $fieldId
          value: { singleSelectOptionId: $optionId }
        }
      ) {
        projectV2Item {
          id
        }
      }
    }
    """
    await ghe_graphql(
        mutation,
        {
            "projectId": PROJECT_NODE_ID,
            "itemId": item_node_id,
            "fieldId": STATUS_FIELD_ID,
            "optionId": option_id,
        },
    )


async def comment_on_issue(repo_full_name: str, issue_number: int, body: str) -> None:
    url = f"{GHE_API_BASE}/repos/{repo_full_name}/issues/{issue_number}/comments"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    async with httpx.AsyncClient(timeout=15.0) as http_client:
        resp = await http_client.post(url, json={"body": body}, headers=headers)
        resp.raise_for_status()


def create_worker_k8s_job(
    repo_full_name: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    project_item_id: str,
) -> str:
    safe_repo = re.sub(r"[^a-z0-9-]", "-", repo_full_name.lower())[:25].strip("-")
    timestamp = int(time.time())
    job_name = f"ai-agent-{safe_repo}-{issue_number}-{timestamp}"

    env_vars = [
        client.V1EnvVar(name="GHE_HOST", value=GHE_HOST),
        client.V1EnvVar(name="REPO_FULL_NAME", value=repo_full_name),
        client.V1EnvVar(name="ISSUE_NUMBER", value=str(issue_number)),
        client.V1EnvVar(name="ISSUE_TITLE", value=issue_title),
        client.V1EnvVar(name="ISSUE_BODY", value=issue_body or ""),
        client.V1EnvVar(name="PROJECT_ITEM_ID", value=project_item_id),
        client.V1EnvVar(name="VERIFY_CMD", value=VERIFY_CMD),
        client.V1EnvVar(name="MAX_RETRIES", value=MAX_RETRIES),
        client.V1EnvVar(
            name="GITHUB_TOKEN",
            value_from=client.V1EnvVarSource(
                secret_key_ref=client.V1SecretKeySelector(
                    name=WORKER_SECRET_NAME, key="GITHUB_TOKEN"
                )
            ),
        ),
        client.V1EnvVar(
            name="OPENAI_BASE_URL",
            value_from=client.V1EnvVarSource(
                secret_key_ref=client.V1SecretKeySelector(
                    name=WORKER_SECRET_NAME, key="OPENAI_BASE_URL"
                )
            ),
        ),
        client.V1EnvVar(
            name="OPENAI_API_KEY",
            value_from=client.V1EnvVarSource(
                secret_key_ref=client.V1SecretKeySelector(
                    name=WORKER_SECRET_NAME, key="OPENAI_API_KEY"
                )
            ),
        ),
        client.V1EnvVar(
            name="OPENAI_MODEL",
            value_from=client.V1EnvVarSource(
                secret_key_ref=client.V1SecretKeySelector(
                    name=WORKER_SECRET_NAME, key="OPENAI_MODEL"
                )
            ),
        ),
    ]

    container = client.V1Container(
        name="coding-agent",
        image=WORKER_IMAGE,
        image_pull_policy="IfNotPresent",
        env=env_vars,
        resources=client.V1ResourceRequirements(
            requests={"cpu": "500m", "memory": "1Gi"},
            limits={"cpu": "2000m", "memory": "4Gi"},
        ),
    )

    pod_spec = client.V1PodSpec(
        restart_policy="Never",
        containers=[container],
        automount_service_account_token=False,
    )

    pod_template = client.V1PodTemplateSpec(
        metadata=client.V1ObjectMeta(
            labels={
                "app": "ai-coding-worker",
                "issue": str(issue_number),
            }
        ),
        spec=pod_spec,
    )

    job_spec = client.V1JobSpec(
        template=pod_template,
        backoff_limit=0,
        active_deadline_seconds=JOB_TIMEOUT_SECONDS,
        ttl_seconds_after_finished=JOB_TTL_SECONDS,
    )

    job = client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=client.V1ObjectMeta(
            name=job_name,
            namespace=K8S_NAMESPACE,
            labels={
                "app": "ai-coding-worker",
                "managed-by": "ai-orchestrator",
            },
        ),
        spec=job_spec,
    )

    batch_v1.create_namespaced_job(namespace=K8S_NAMESPACE, body=job)
    return job_name


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.post("/webhook/ghe")
async def handle_ghe_webhook(
    request: Request,
    x_github_event: Optional[str] = Header(default=None),
    x_hub_signature_256: Optional[str] = Header(default=None),
):
    raw_body = await request.body()
    if not verify_github_signature(raw_body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    payload = await request.json()
    logger.info("Received GHE event: %s (action=%s)", x_github_event, payload.get("action"))

    # 1. 监听 Projects V2 卡片状态流转事件
    if x_github_event == "projects_v2_item" and payload.get("action") == "edited":
        changes = payload.get("changes", {})
        field_value = changes.get("field_value", {})
        if field_value.get("field_name") != "Status":
            return {"status": "ignored", "reason": "not status field change"}

        item_node_id = payload.get("projects_v2_item", {}).get("node_id")
        if not item_node_id:
            return {"status": "ignored", "reason": "missing item node_id"}

        item_details = await get_project_item_details(item_node_id)
        current_status = (item_details.get("fieldValueByName") or {}).get("name")
        if current_status != TRIGGER_STATUS_NAME:
            return {"status": "ignored", "reason": f"status is {current_status}"}

        content = item_details.get("content") or {}
        issue_number = content.get("number")
        repo_full_name = (content.get("repository") or {}).get("nameWithOwner")
        if not issue_number or not repo_full_name:
            return {"status": "ignored", "reason": "item is not a linked Issue"}

        # 组装 Issue 正文及近期评论上下文
        issue_title = content.get("title", "")
        issue_body = content.get("body", "")
        comments = (content.get("comments") or {}).get("nodes") or []
        if comments:
            comments_text = "\n\n".join(
                f"- @{c['author']['login']}: {c['body']}"
                for c in comments
                if c.get("author")
            )
            issue_body = f"{issue_body}\n\n### 历史讨论上下文\n{comments_text}"

        # 流转卡片状态 -> In Progress
        await update_project_item_status(item_node_id, IN_PROGRESS_OPTION_ID)

        # 下发 K8S Job
        job_name = create_worker_k8s_job(
            repo_full_name=repo_full_name,
            issue_number=issue_number,
            issue_title=issue_title,
            issue_body=issue_body,
            project_item_id=item_node_id,
        )

        await comment_on_issue(
            repo_full_name,
            issue_number,
            f"🚀 已触发 AI Coding Agent 自动化任务，正在 Kubernetes 隔离沙箱 (`{job_name}`) 中处理...",
        )
        logger.info("Dispatched K8S Job %s for %s#%s", job_name, repo_full_name, issue_number)
        return {"status": "dispatched", "job_name": job_name}

    return {"status": "ignored", "event": x_github_event}
