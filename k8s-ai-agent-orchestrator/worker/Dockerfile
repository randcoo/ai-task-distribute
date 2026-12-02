FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

# 安装基础研发工具、Git、GitHub CLI (gh)、Python、Node.js
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    jq \
    make \
    build-essential \
    python3 \
    python3-pip \
    python3-venv \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

# 安装 GitHub CLI (gh)
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | tee /etc/apt/sources.list.d/github-cli.list > /dev/null \
    && apt-get update && apt-get install -y gh \
    && rm -rf /var/lib/apt/lists/*

# ==============================================================================
# TODO: 请在此处替换为你的 Codex CLI 或内部 AI CLI 安装命令
# 示例 1 (Codex CLI): RUN npm install -g @openai/codex
# 示例 2 (内部 CLI): COPY ./ai-cli /usr/local/bin/ai-cli && chmod +x /usr/local/bin/ai-cli
# ==============================================================================
RUN npm install -g @openai/codex || true

# 创建非 root 工作用户提升沙箱安全性
RUN useradd -m -s /bin/bash agent && mkdir -p /workspace && chown -R agent:agent /workspace
USER agent
WORKDIR /workspace

COPY --chown=agent:agent entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
