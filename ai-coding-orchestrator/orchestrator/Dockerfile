# syntax=docker/dockerfile:1
# Orchestrator image: thin Python runtime that receives GHE Webhooks and
# creates Kubernetes Jobs.  Runs as a non-root user.

FROM python:3.12-slim AS runtime

WORKDIR /app

# Install system deps (none strictly needed beyond Python, kept minimal).
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Copy and install Python dependencies (layer-cached).
COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Application code.
COPY main.py config.py ./

# Non-root user + ownership.
RUN useradd -u 10001 -m orchestrator \
    && chown -R orchestrator:orchestrator /app
USER orchestrator

EXPOSE 8080

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD curl -fsS http://localhost:8080/healthz || exit 1

CMD ["python", "main.py"]
