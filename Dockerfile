# devon-agent: the agent as a container, for running inside the cluster (deploy/devon, one release per namespace).
#   docker build -t devon-agent:0.1.0 .
# The scoreboard, policies and fake LLM come along; .env never does (see .dockerignore).
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY agent agent
COPY chaos chaos
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim
ARG TARGETARCH=amd64
ARG KUBECTL_VERSION=v1.38.0
ARG KUBECONFORM_VERSION=v0.6.7
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl \
 && curl -fsSL -o /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" \
 && chmod 755 /usr/local/bin/kubectl \
 && mkdir -p /opt/devon/bin \
 && curl -fsSL "https://github.com/yannh/kubeconform/releases/download/${KUBECONFORM_VERSION}/kubeconform-linux-${TARGETARCH}.tar.gz" \
    | tar -xz -C /opt/devon/bin kubeconform \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY scoreboard scoreboard
COPY infra/policies infra/policies
# Writable state lives in /data (incident DB, gitops clone, generated kubeconfigs); everything else is read-only.
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 HOME=/data \
    DB_PATH=/data/devon.db GITOPS_WORKDIR=/data/gitops BIN_DIR=/opt/devon/bin POLICIES_DIR=/app/infra/policies \
    KUBECONFIG_READ=/data/kube/devon-agent.kubeconfig KUBECONFIG_GATE=/data/kube/devon-gate.kubeconfig \
    KUBECONFIG_ACTOR=/data/kube/devon-actor.kubeconfig
RUN mkdir -p /data && chown 65532:65532 /data
USER 65532:65532
EXPOSE 8088
CMD ["devon-agent"]
