#!/usr/bin/env bash
set -euo pipefail

# ================= 1. 环境变量校验 =================
: "${GITHUB_TOKEN:?必须提供 GITHUB_TOKEN}"
: "${GHE_HOST:?必须提供 GHE_HOST，例如 github.internal.com}"
: "${REPO_FULL_NAME:?必须提供 REPO_FULL_NAME，例如 org/repo}"
: "${ISSUE_NUMBER:?必须提供 ISSUE_NUMBER}"
: "${ISSUE_TITLE:?必须提供 ISSUE_TITLE}"
: "${ISSUE_BODY:=无详细描述}"
: "${MAX_RETRIES:=3}"
: "${VERIFY_CMD:=make verify}"

BRANCH_NAME="ai/issue-${ISSUE_NUMBER}"
WORK_DIR="/workspace/repo"

# 配置 Git 与 GitHub CLI (适配企业内网 GHE)
export GH_HOST="${GHE_HOST}"
export GH_TOKEN="${GITHUB_TOKEN}"
git config --global user.name "AI-Coding-Agent[bot]"
git config --global user.email "ai-agent@${GHE_HOST}"

echo ">>> [1/5] 克隆仓库 ${REPO_FULL_NAME} 并创建分支 ${BRANCH_NAME}..."
git clone "https://x-access-token:${GITHUB_TOKEN}@${GHE_HOST}/${REPO_FULL_NAME}.git" "${WORK_DIR}"
cd "${WORK_DIR}"
git checkout -b "${BRANCH_NAME}"

# ================= 2. 组装初始上下文 Prompt =================
AGENTS_RULES=""
if [ -f "AGENTS.md" ]; then
    AGENTS_RULES=$(cat AGENTS.md)
fi

INITIAL_PROMPT=$(cat <<EOF
你是一个资深的软件工程师，正在自动化流水线中解决一个 GitHub Issue。
请严格遵守以下仓库开发规范：
${AGENTS_RULES}

【任务目标】
Issue #${ISSUE_NUMBER}: ${ISSUE_TITLE}

【详细描述】
${ISSUE_BODY}

【执行要求】
1. 直接修改仓库代码完成需求，并补充对应的单元测试。
2. 严禁删除或削弱现有的测试用例断言。
3. 完成后请确保代码能通过 \`${VERIFY_CMD}\` 检查。
EOF
)

# 封装 AI CLI 调用函数（根据内部 CLI 实际参数调整）
run_ai_cli() {
    local prompt="$1"
    if command -v ai-cli >/dev/null 2>&1; then
        ai-cli run --yes --prompt "${prompt}"
    else
        codex --approval-mode full-auto -q "${prompt}"
    fi
}

echo ">>> [2/5] 启动 AI Agent 进行首次代码生成..."
run_ai_cli "${INITIAL_PROMPT}"

# 检查是否产生了任何代码修改
if [ -z "$(git status --porcelain)" ]; then
    echo ">>> 未检测到任何文件变更，退出任务。"
    gh issue comment "${ISSUE_NUMBER}" --body "🤖 AI Agent 分析后未生成任何代码变更，请检查 Issue 描述是否足够清晰。"
    exit 1
fi

# ================= 3. 质量门禁自愈循环 (最多重试 MAX_RETRIES 次) =================
VERIFY_PASSED=false
LAST_ERROR_LOG=""

for (( i=1; i<=MAX_RETRIES; i++ )); do
    echo ">>> [3/5] 执行第 ${i}/${MAX_RETRIES} 次质量门禁校验 (${VERIFY_CMD})..."

    set +e
    VERIFY_OUTPUT=$(eval "${VERIFY_CMD}" 2>&1)
    EXIT_CODE=$?
    set -e

    if [ ${EXIT_CODE} -eq 0 ]; then
        echo ">>> ✅ 质量门禁校验通过！"
        VERIFY_PASSED=true
        break
    else
        echo ">>> ❌ 第 ${i} 次校验失败 (Exit Code: ${EXIT_CODE})。"
        LAST_ERROR_LOG=$(echo "${VERIFY_OUTPUT}" | tail -n 150)

        if [ "${i}" -lt "${MAX_RETRIES}" ]; then
            echo ">>> 将错误日志回传给 AI Agent 进行自动修复..."
            FIX_PROMPT=$(cat <<EOF
你刚才的代码修改未能通过本地质量门禁校验（\`${VERIFY_CMD}\`）。
请仔细分析以下错误输出并修复问题（注意：严禁通过删除或跳过测试用例来绕过错误）：

【错误日志（最后 150 行）】
\`\`\`text
${LAST_ERROR_LOG}
\`\`\`
EOF
)
            run_ai_cli "${FIX_PROMPT}"
        fi
    fi
done

# ================= 4. 提交代码并创建 PR / Draft PR =================
echo ">>> [4/5] 提交代码变更至远程分支..."
git add -A

if [ "${VERIFY_PASSED}" = true ]; then
    git commit -m "feat: resolve issue #${ISSUE_NUMBER} - ${ISSUE_TITLE}"
    git push -u origin "${BRANCH_NAME}"

    echo ">>> [5/5] 创建正式 Pull Request..."
    PR_URL=$(gh pr create \
        --title "feat: ${ISSUE_TITLE} (#${ISSUE_NUMBER})" \
        --body "🤖 本 PR 由 AI Coding Agent 自动生成，已通过本地门禁校验（\`${VERIFY_CMD}\`）。

Closes #${ISSUE_NUMBER}

### 自检清单
- [x] 本地静态检查与构建通过
- [x] 本地单元测试通过
- [ ] 待人类工程师 Code Review" \
        --head "${BRANCH_NAME}")

    gh issue comment "${ISSUE_NUMBER}" --body "✅ AI Agent 已完成开发并通过本地验证，已提交 PR：${PR_URL}"
else
    git commit -m "wip: partial fix for issue #${ISSUE_NUMBER} (verify failed)"
    git push -u origin "${BRANCH_NAME}"

    echo ">>> [5/5] 门禁未通过，创建 Draft PR 并呼叫人工介入..."
    PR_URL=$(gh pr create \
        --draft \
        --title "[WIP/AI-Failed] ${ISSUE_TITLE} (#${ISSUE_NUMBER})" \
        --body "⚠️ AI Agent 经过 ${MAX_RETRIES} 轮尝试后仍未完全通过本地门禁（\`${VERIFY_CMD}\`），已自动转为 Draft PR 请求人工接管。

关联 Issue: #${ISSUE_NUMBER}

### 最后一次报错摘要
\`\`\`text
${LAST_ERROR_LOG}
\`\`\`" \
        --head "${BRANCH_NAME}")

    gh issue comment "${ISSUE_NUMBER}" --body "⚠️ AI Agent 经过 ${MAX_RETRIES} 轮修复仍未通过本地门禁测试，已生成草稿 PR 供人工接管：${PR_URL}"
    exit 1
fi
