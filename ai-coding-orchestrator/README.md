# Kubernetes-Based Asynchronous AI Coding Agent Orchestrator

An end-to-end system that turns a **GitHub Projects (V2)** card into a
self-contained, auto-disposable **Kubernetes Job** that runs an AI coding CLI
(`codex` / internal `ai-cli`) in headless mode, opens a Pull Request, and
reports back to the issue.

```
 GHE Projects card ──move to "AI-Ready"──▶ GHE Webhook (projects_v2_item)
                                              │  signed (X-Hub-Signature-256)
                                              ▼
                              Orchestrator (FastAPI)
                                              │
        ┌─────────────────────────────────────┼──────────────────────────────┐
        ▼                                     ▼                              ▼
  GHE GraphQL                        GHE GraphQL                  Kubernetes
  read issue + comments              update card → In Progress      create Job
  post "started" comment             + issue comment                (ai-coding-worker)
        └─────────────────────────────────────┼──────────────────────────────┘
                                              ▼
                              One-shot K8S Pod (worker sandbox)
                              clone → run codex/ai-cli → commit
                              push → gh pr create → (Closes #N)
                                              ▼
                              TTL auto-cleanup after finish
```

---

## Directory layout

```
ai-coding-orchestrator/
├── orchestrator/
│   ├── main.py              # FastAPI webhook, GHE GraphQL, K8S Job creation
│   ├── config.py            # typed env config
│   ├── requirements.txt
│   └── Dockerfile
├── worker/
│   ├── entrypoint.sh        # clone → AI CLI → commit → PR
│   ├── codex-placeholder    # stand-in for the real codex CLI
│   ├── ai-cli-placeholder   # stand-in for the internal ai-cli
│   └── Dockerfile
├── deploy/
│   └── k8s-manifests.yaml   # Namespace, RBAC, Secrets, Deployment, Service
└── README.md
```

---

## 1. GHE Webhook configuration

### Event type

Create a Webhook on the GHE **organization** (or the relevant repository) that
points at your orchestrator ingress:

| Field | Value |
|---|---|
| Payload URL | `https://orchestrator.internal.example.com/webhook` |
| Content type | `application/json` |
| Secret | the same value you store in `WEBHOOK_SECRET` (Secret `ai-orchestrator-secrets`) |
| Events | **Select "Let me choose events" →** |

Tick exactly this event:

* **`projects_v2_item`** — fires when a card is created, edited, or **moved
  between options** on a Projects v2 board. This is the trigger for "moved to
  AI-Ready".

> The orchestrator only reacts to `projects_v2_item` whose action is
> `card_moved` / `card_created` **and** whose current status option equals the
> configured *AI-Ready* option id. All other deliveries return `200 ignored`.

### Discovering the Project, Status field, and option ids

The orchestrator needs four identifiers from your GHE board. Find them with one
GraphQL introspection query (run it from the GHE *Settings → Developer
tools → GraphQL* console, or with `gh api graphql`).

```graphql
query {
  organization(login: "acme") {   # or owner: "acme"
    projectV2(id: "PVT_abc123") {   # URL id; see below
      id
      title
      fields(first: 100) {
        nodes {
          ... on ProjectV2SingleSelectField {
            id
            name
            options { id name }
          }
        }
      }
    }
  }
}
```

* **Project id** – the URL `.../projects/123` maps to the GraphQL id
  `PVT_<opaque>`; the board's *Settings* screen shows it, or use
  `owner: "acme" { projectV2(number: 123) { id } }`.
* **Status field id** – the `SDF_...` id of the field named `Status`
  (or your custom single-select field).
* **AI-Ready option id** – the option id of the `AI-Ready` option under that
  field.
* **In-Progress option id** – same for `In Progress`.

Store all four in the `ai-orchestrator-secrets` Secret.

> **Why options map to an enum:** GHE's
> `updateProjectV2ItemStatus` mutation only accepts the
> `ProjectV2ItemStatus` enum (`TODO | IN_PROGRESS | DONE`). The orchestrator
> therefore accepts either the enum string (`IN_PROGRESS`) or a friendly name
> (`in-progress`) for `GHE_IN_PROGRESS_OPTION_ID`. Use the enum string for
> `AI-Ready` if your board uses a custom "AI-Ready" option that does not map
> cleanly to `TODO`; the detection logic compares the *raw option id* from the
> webhook against `GHE_AI_READY_OPTION_ID`.

---

## 2. Environment variables

### Orchestrator (container env / Secret `ai-orchestrator-secrets`)

| Variable | Required | Default | Description |
|---|---|---|---|
| `WEBHOOK_SECRET` | yes | — | Shared secret for HMAC-SHA256 signature check. |
| `GITHUB_TOKEN` | yes | — | GHE PAT with `repo` + `admin:projects` scopes. |
| `GHE_BASE_URL` | yes | — | `https://ghe.example.com`. |
| `GITHUB_API` | no | `$GHE_BASE_URL/api/v3` | REST base. |
| `GHE_GRAPHQL` | no | `$GHE_BASE_URL/api/graphql` | GraphQL base. |
| `GHE_PROJECT_ID` | yes | — | `PVT_...` board id. |
| `GHE_STATUS_FIELD_ID` | yes | — | `SDF_...` status field id. |
| `GHE_AI_READY_OPTION_ID` | yes | — | Option id of *AI-Ready* (or enum `TODO`). |
| `GHE_IN_PROGRESS_OPTION_ID` | yes | — | Option id / enum for *In Progress*. |
| `NAMESPACE` | no | `ai-orchestrator` | Target namespace for Jobs. |
| `WORKER_IMAGE` | yes | — | Worker image reference. |
| `K8S_IN_CLUSTER` | no | `true` | `true` → in-cluster config; `false` → `~/.kube/config`. |
| `OPENAI_BASE_URL` | no | — | Forwarded to worker env. |
| `OPENAI_API_KEY` | no | — | Forwarded to worker env. |
| `OPENAI_MODEL` | no | `gpt-4o-mini` | Forwarded to worker env. |
| `DEFAULT_BRANCH` | no | `main` | Base branch for clones. |
| `REVERT_CARD_ON_FAILURE` | no | `false` | Move card off In Progress (to AI-Ready or `FAILED_OPTION_ID`) if Job launch fails. |
| `FAILED_OPTION_ID` | no | _(empty)_ | In-Progress→Failed target option when `REVERT_CARD_ON_FAILURE` is set. |
| `ALLOW_DEV_NO_SIGNATURE` | no | `false` | Dev-only: accept unsigned webhooks. |
| `LOG_LEVEL` | no | `INFO` | Logging level. |

### Worker (injected per-Job by the orchestrator)

| Variable | Source | Description |
|---|---|---|
| `GITHUB_TOKEN` | orchestrator env | Used for git + gh + REST. |
| `GHE_BASE_URL` | orchestrator env | GHE host for clone URL. |
| `REPO` | orchestrator env | `org/name`. |
| `ISSUE_NUMBER` | orchestrator env | `N`. |
| `ISSUE_TITLE` / `ISSUE_BODY` | orchestrator env | Issue text. |
| `ISSUE_COMMENTS` | orchestrator env | JSON array of recent comments. |
| `DEFAULT_BRANCH` | orchestrator env | Base branch. |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | `ai-worker-secrets` | Drives `codex` / `ai-cli`. |
| `AI_CLI` | worker default | `codex` or `ai-cli`. |

---

## 3. Build & deploy

```bash
# 1) Build + push images to your registry.
docker build -t ghe.local/ai-coding-orchestrator:latest orchestrator/
docker push  ghe.local/ai-coding-orchestrator:latest
docker build -t ghe.local/ai-coding-worker:latest worker/
docker push  ghe.local/ai-coding-worker:latest

# 2) Fill in real values in deploy/k8s-manifests.yaml (Secrets, GHE_BASE_URL,
#    ingress host, image pull secrets if private).
kubectl apply -f deploy/k8s-manifests.yaml

# 3) Verify the orchestrator is healthy.
kubectl -n ai-orchestrator get pods -l app.kubernetes.io/name=ai-orchestrator
kubectl -n ai-orchestrator logs deploy/ai-orchestrator
```

### Point the GHE Webhook at the orchestrator

Create the Webhook on the GHE organization (Settings → Webhooks) with the
`projects_v2_item` event enabled and the shared `WEBHOOK_SECRET`. The ingress
route is `/webhook`.

---

## 4. Testing without a live LLM

The worker image ships two **placeholder CLIs** that implement the same
`exec --yolo --prompt <file>` surface as the real `codex` / `ai-cli`:

* `CODX_PLACEHOLDER_EDIT=1 CODEX_EDIT_FILE=README.md CODEX_EDIT_CONTENT="edit"`
  makes a deterministic file edit so the commit + PR path is exercised.
* Without it, the placeholder makes no changes and the entrypoint reports
  "no changes" and posts a comment — exercising the failure path.

Run a single Job by hand:

```bash
kubectl -n ai-orchestrator apply -f - <<'YAML'
# (see the commented Job block in deploy/k8s-manifests.yaml)
YAML
kubectl -n ai-orchestrator logs job/ai-agent-issue-123-<ts> -f
```

Replace the placeholder `COPY ./codex-placeholder /usr/local/bin/codex` lines
in `worker/Dockerfile` with your real CLI installation to go to production.

---

## 5. Security notes

### Four defences against test tampering

An AI coding agent is an untrusted actor that may edit tests to make its own
PR pass. The pipeline layers four independent gates so that no single bug
opens the whole chain:

| # | Defence | Where | Stops |
|---|---------|-------|-------|
| 1 | **Prompt guard** | `worker/entrypoint.sh` | "Cheat the tests" issues |
| 2 | **Re-entry lock + Job-failure rollback** | `orchestrator/main.py` | Duplicate Jobs from GHE retries; card deadlock when launch fails |
| 3 | **Local anti-cheat + circuit breaker** | `worker/entrypoint.sh` | Agent touching test files / dependencies / assertions before commit; 3-strike failure opens a *Draft* PR labelled `ai-failed` |
| 4 | **Independent CI test-tamper detector** | `.github/scripts/detect-test-tampering.sh` + `ai-guard.yml` | A model-blind second gate that labels the PR `needs-security-review` and posts a warning comment |

Layers 3 and 4 are deliberately *different implementations* (the worker guard
is bash in the Pod; the CI detector is a separate script), so a bypass of one
does not automatically bypass the other - this is the maker-checker split.

### RBAC, secrets, Job safety, hardening

* **Least-privilege RBAC** – the orchestrator SA can only create/read
  `batch/v1` Jobs and read Pods/logs/events in one namespace. The worker SA
  has **no** K8s API access at all (`automountServiceAccountToken: false`).
* **Secrets** – use `stringData` in the template only for onboarding. Migrate
  to SealedSecrets / Vault / external-secrets-operator before production.
* **Job safety** – `activeDeadlineSeconds: 900`, `ttlSecondsAfterFinished: 600`,
  `backoffLimit: 0`, `restartPolicy: Never` guarantee a Job cannot run
  unbounded, retry forever, or leave zombie Pods.
* **Pod hardening** – `runAsNonRoot`, `allowPrivilegeEscalation: false`,
  `readOnlyRootFilesystem: true` (with a writable `/workspace` emptyDir),
  `capabilities: drop: [ALL]`.
* **Webhook auth** – every delivery is HMAC-SHA256 verified; unsigned
  deliveries are rejected unless `ALLOW_DEV_NO_SIGNATURE=true`.

---

## 6. Operations

* **Re-trigger a card** – move the card back to `AI-Ready`; the webhook fires
  again and a fresh Job is created.
* **Inspect a failed Job** –
  `kubectl -n ai-orchestrator logs -l app.kubernetes.io/name=ai-coding-worker`.
* **TTL** – finished Jobs are auto-deleted after 600 s; their history lives in
  GHE (the PR / issue comment).
* **Scale** – the orchestrator is stateless; run ≥ 2 replicas and let GHE
  Webhooks load-balance. Concurrency is bounded by cluster capacity + any
  LimitRange / ResourceQuota you add.

## Changelog (quality-gate hardening)

### 1. Re-entry lock (idempotency) — orchestrator

GHE webhook deliveries are *at-least-once*. A delivery timeout triggers a
retry that must not spawn a second Job for the same issue.

* `main._find_active_jobs_for_issue_sync` lists Jobs labelled
  `issue-number=<n>` in the namespace and returns the name of any that is not
  in a terminal state (``.status.succeeded``/``.failed`` unset).
* `_orchestrate` checks this before launching and returns
  `{handled:false, reason:"duplicate-delivery"}` when an active Job exists,
  so the card stays in `In Progress` without a second launch.
* A K8s `409 Conflict` on create (two deliveries in parallel) is treated as
  the same "duplicate-delivery" outcome, not an error.

### 2. Job-launch-failure rollback — orchestrator

If Job creation fails (RBAC, ResourceQuota, API outage), a card stuck in
`In Progress` is a silent dead-end. The new `_rollback_card`:

1. moves the card back off `In Progress` — to `AI-Ready` by default, or to a
   configurable `GHE_FAILED_OPTION_ID` when `REVERT_CARD_ON_FAILURE` is set
   and a failed option exists;
2. posts a clear failure comment to the issue with the K8s error.

The webhook response reports `{handled:false, reason:"job-launch-failed",
error:<k8s error>}` so operators can distinguish "launch failed" from
"duplicate delivery". A no-cluster dev/test environment instead reports
`reason:"no-cluster-attached"` (via `_k8s_available()`).

### 3. Local anti-cheat + circuit breaker — worker

`worker/entrypoint.sh` runs a bounded loop (`MAX_GATE_RETRIES`, default 3):

* **Anti-cheat guard** (`_guard_and_commit`) before every commit:
  * restores any test file the agent touched (`git checkout --`),
  * blocks commit if a new test file was *added* (a test that asserts `True`),
  * restores any dependency manifest the agent modified.
* **Circuit breaker**: after `MAX_GATE_RETRIES` failed rounds, the worker
  opens a **Draft** PR with the `ai-failed` label and a summary comment
  instead of a normal PR, so the failure is visible but cannot be merged by
  accident.
* **Prompt guard**: the assembled prompt carries an explicit rule that the
  agent must not disable/skip/replace assertions or edit dependency
  manifests to make the build green.

### 4. Independent CI test-tamper detector — GHA

* `.github/scripts/detect-test-tampering.sh` — a model-blind diff scan of
  `base...head` for the five tamper classes:
  1. test files touched at all (`git diff --name-only`),
  2. new test files added,
  3. dependency manifests modified,
  4. skip/disable patterns in the diff (`@pytest.mark.skip`, `t.Skip()`,
     `test.skip`, `pytest.skip`, `@Ignore`),
  5. deleted `assert`/`expect` lines that were not re-added.
* `.github/workflows/ai-guard.yml` runs three jobs on `ai/*` PRs:
  * **secret-scan** — `gitleaks` against `.gitleaks.toml`, uploads a report;
  * **test-tamper** — the detector above; on violation adds the
    `needs-security-review` label and posts an actionable warning comment;
  * **ai-review** — an independent maker-checker LLM review (read-only) on the
    diff, posted as a comment for human triage.

> On GHE, deploy `ai-guard.yml` to the GHE Actions runner pool; `GITHUB_TOKEN`
> issued by GHE has the right scopes for `gh pr comment` / `gh api`.

### Supporting additions

* `deploy/k8s-manifests.yaml` — added `ResourceQuota`, `LimitRange`, and
  `NetworkPolicy` (egress isolation to GHE + LLM registry; the worker has no
  K8s API access) to the namespace.
* `.gitleaks.toml` — secret-scanning config with GHE- and cloud-specific
  patterns.
* `AGENTS.md` — strict rules for the AI agent: the four tamper classes,
  dependency allow-list, no `--no-verify`, no new test files.
