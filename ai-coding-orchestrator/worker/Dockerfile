# syntax=docker/dockerfile:1
# AI Coding Worker - ephemeral sandbox that clones a repo, runs the AI coding
# CLI in headless mode, and opens a PR.  Each Pod is a fresh, disposable
# sandbox; nothing persists between Jobs.

FROM debian:trixie-slim

ARG CODX_CLI_PLACEHOLDER=1

WORKDIR /workspace
RUN useradd -u 1000 -m coder && chown -R coder:coder /workspace
USER coder

# --------------------------------------------------------------------------- #
# Base toolchain
# --------------------------------------------------------------------------- #
# git + gh CLI + common interpreters for test suites (python3/node/go/cargo).
# `make` is installed because the default gate command is `make verify`.
# `gitleaks` is a light secret-scan the worker can run *before* commit as an
# extra safety net (the authoritative scan still happens in ai-guard CI).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git \
        make \
        curl \
        ca-certificates \
        jq \
        python3 \
        python3-venv \
        python3-pip \
        nodejs \
        npm \
    && rm -rf /var/lib/apt/lists/*

# gitleaks (best-effort; the CI scan is authoritative).  If the binary
# download fails the worker falls back to relying on the ai-guard CI check.
ARG GITLEAKS_VERSION=v8.18.4
RUN curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_x86_64.tar.gz" \
        | tar -xz -C /usr/local/bin gitleaks \
    && chmod +x /usr/local/bin/gitleaks \
    || echo "gitleaks prebuild download failed; worker will rely on ai-guard CI scan"

# GitHub CLI.  Pin a version for reproducibility.
ARG GH_VERSION=2.62.0
RUN curl -fsSL "https://github.com/cli/cli/releases/download/gh_${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" \
        | tar -xz -C /usr/local/bin gh \
    && chmod +x /usr/local/bin/gh \
    || { echo "gh prebuild download failed; falling back to apt"; apt-get update && apt-get install -y --no-install-recommends gh || true; }

# --------------------------------------------------------------------------- #
# AI CLI (codex / ai-cli).
#
# In production this image is built WITH the internal CLI pre-installed at
# /usr/local/bin/codex (or `ai-cli`).  For local/dev scaffolding we install a
# lightweight placeholder so the entrypoint's non-interactive path can be
# exercised end-to-end.
# --------------------------------------------------------------------------- #
COPY ./codex-placeholder /usr/local/bin/codex
RUN chmod +x /usr/local/bin/codex
COPY ./ai-cli-placeholder /usr/local/bin/ai-cli
RUN chmod +x /usr/local/bin/ai-cli

# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #
COPY ./entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV CODX_CLI=codex \
    GH_HOST= \
    HOME=/home/coder

ENTRYPOINT ["/entrypoint.sh"]
