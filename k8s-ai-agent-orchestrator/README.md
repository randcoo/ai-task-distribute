# K8S 异步 AI Coding Agent 自动化研发编排系统

本套脚手架实现了从 **GitHub Enterprise (GHE) Projects V2** 触发任务 -> **Kubernetes 动态创建隔离 Job 沙箱** -> **AI CLI 自动编码 + 质量门禁自愈循环** -> **自动提 PR 并回写状态** 的完整闭环。

## 目录结构

```text
k8s-ai-agent-orchestrator/
├── orchestrator/                  # 编排调度服务 (FastAPI + K8S Client)
│   ├── main.py                    # Webhook 接收、GHE GraphQL 交互、动态创建 K8S Job
│   ├── requirements.txt           # Python 依赖
│   └── Dockerfile                 # Orchestrator 镜像构建文件
├── worker/                        # K8S Job 沙箱执行器
│   ├── entrypoint.sh              # 核心执行流：拉代码 -> AI 编码 -> 门禁自愈 -> 提 PR
│   └── Dockerfile                 # Worker 沙箱镜像构建文件
├── deploy/                        # Kubernetes 部署清单
│   └── k8s-manifests.yaml         # Namespace, RBAC, Secret, Deployment, Service, NetworkPolicy
├── repo-templates/                # 放入业务代码仓库的规范与防作弊门禁模板
│   ├── AGENTS.md                  # 仓库级 AI 研发契约规范
│   └── .github/workflows/
│       └── ai-guard.yml           # GHE Actions PR 防作弊与安全卡点
└── README.md                      # 本文档
```

## 快速部署步骤

### 第一步：构建并推送镜像
将 `orchestrator` 和 `worker` 打包推送到你的企业内部镜像仓库（替换 `<YOUR_REGISTRY>`）：

```bash
# 1. 构建 Orchestrator 镜像
docker build -t <YOUR_REGISTRY>/ai-orchestrator:v1.0.0 ./orchestrator
docker push <YOUR_REGISTRY>/ai-orchestrator:v1.0.0

# 2. 构建 Worker 沙箱镜像（请先在 worker/Dockerfile 中替换你的内部 ai-cli 安装命令）
docker build -t <YOUR_REGISTRY>/ai-coding-worker:v1.0.0 ./worker
docker push <YOUR_REGISTRY>/ai-coding-worker:v1.0.0
```

### 第二步：获取 GHE Projects V2 的字段 ID
你需要通过 GHE GraphQL API 获取以下 3 个关键 ID（可使用 `gh api graphql` 查询）：
1. `PROJECT_NODE_ID`：Projects V2 的全局 Node ID（如 `PVT_kwDO...`）
2. `STATUS_FIELD_ID`：Projects 中 `Status` 单选字段的 ID（如 `PVTSSF_lADO...`）
3. `IN_PROGRESS_OPTION_ID`：`Status` 字段中 `In Progress` 选项的 ID（如 `47fc9ee4`）
4. `IN_REVIEW_OPTION_ID`：`Status` 字段中 `In Review` 选项的 ID（如 `df73e18b`）

查询示例命令（将 `<ORG>` 和 `<PROJECT_NUMBER>` 替换为实际值）：
```bash
GH_HOST=github.internal.com gh api graphql -f query='
  query($org: String!, $number: Int!) {
    organization(login: $org) {
      projectV2(number: $number) {
        id
        fields(first: 20) {
          nodes {
            ... on ProjectV2SingleSelectField {
              id
              name
              options {
                id
                name
              }
            }
          }
        }
      }
    }
  }
' -f org="<ORG>" -F number=1
```

### 第三步：修改配置并部署到 K8S
1. 打开 `deploy/k8s-manifests.yaml`，搜索并替换所有 `REPLACE_ME_*` 占位符：
   - 镜像地址 (`<YOUR_REGISTRY>/...`)
   - GHE 域名、Webhook Secret、PAT Token (`GITHUB_TOKEN`)
   - 内部 OpenAI 兼容接口地址与 Key (`OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`)
   - 上一步查到的 Projects V2 ID
2. 执行部署：
```bash
kubectl apply -f deploy/k8s-manifests.yaml
```

### 第四步：配置 GHE Webhook
在你的 GHE 组织（Organization）或仓库 Settings -> Webhooks 中添加 Webhook：
- **Payload URL**：`http://<orchestrator-service-url>/webhook/ghe`
- **Content type**：`application/json`
- **Secret**：与 `k8s-manifests.yaml` 中的 `WEBHOOK_SECRET` 保持一致
- **订阅事件（Let me select individual events）**：
  - 勾选 **`Projects v2 item`**（监听卡片移动到 `AI-Ready` 列）
  - 勾选 **`Pull requests`**（可选，用于监听 AI 创建 PR 后自动将卡片移至 `In Review`）

### 第五步：接入业务仓库
将 `repo-templates/` 下的 `AGENTS.md` 和 `.github/workflows/ai-guard.yml` 复制到需要启用 AI 研发的业务仓库根目录，并确保仓库内已配置统一门禁命令（默认 `make verify`）。
