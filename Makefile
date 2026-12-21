# devon: self-healing Kubernetes agent. `make help` for targets.
SHELL := /bin/bash
# Only these two are read from .env here. .env is not `include`d: make would keep quotes, expand `$` and
# export the result over what the agent itself reads from .env (pydantic), so `make agent` and ./run.sh
# could see different tokens.
env_value = $(shell sed -n 's/^[[:space:]]*$(1)[[:space:]]*=[[:space:]]*//p' .env 2>/dev/null | tail -1 | sed "s/^[\"']//; s/[\"']$$//")
GITOPS_REPO ?= $(or $(call env_value,GITOPS_REPO),rabatkalim/devon-gitops)
KUBE_CONTEXT ?= $(or $(call env_value,KUBE_CONTEXT),kind-devon)
GITOPS_REPO_URL ?= https://github.com/$(GITOPS_REPO).git
KUBECONFORM_VERSION := v0.6.7
KC_OS := $(shell uname -s | tr '[:upper:]' '[:lower:]')
KC_ARCH := $(subst aarch64,arm64,$(subst x86_64,amd64,$(shell uname -m)))

.PHONY: help
help: ## Show targets
	@grep -hE '^[a-z-]+:.*##' Makefile | awk -F':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

.PHONY: deps tools seed up down kubeconfigs agent agent-offline fake-llm test scenarios chaos-list reset barrage shop in-cluster image eval demo-video

deps: ## Install Python dependencies (uv)
	uv sync --python 3.12

tools: ## Download kubeconform into .work/bin (optional: put a kyverno CLI there too)
	mkdir -p .work/bin
	curl -sSL https://github.com/yannh/kubeconform/releases/download/$(KUBECONFORM_VERSION)/kubeconform-$(KC_OS)-$(KC_ARCH).tar.gz | tar -xz -C .work/bin kubeconform
	.work/bin/kubeconform -v

seed: ## Create + seed the gitops-manifests GitHub repo (once)
	GITOPS_REPO=$(GITOPS_REPO) ./infra/seed-gitops.sh

up: ## kind cluster + Prometheus/Alertmanager + ArgoCD + demo app + agent identities
	GITOPS_REPO_URL=$(GITOPS_REPO_URL) ./infra/bootstrap.sh

down: ## Delete the kind cluster
	kind delete cluster --name devon

kubeconfigs: ## Refresh the agent's kubeconfigs (tokens last 7 days)
	KUBE_CONTEXT=$(KUBE_CONTEXT) ./infra/kubeconfigs.sh

agent: ## Run the agent (needs LLM_API_KEY and GITHUB_TOKEN in .env)
	uv run devon-agent

fake-llm: ## Run the scripted offline LLM on :8099
	uv run python -m tests.fake_llm --port 8099

agent-offline: ## Run the agent against the scripted LLM (start `make fake-llm` first)
	LLM_BASE_URL=http://127.0.0.1:8099/v1 LLM_API_KEY=fake LLM_REASONING_EFFORT= uv run devon-agent

test: ## Unit tests (no cluster needed)
	uv run pytest -q

scenarios: ## End-to-end fault scenarios (needs `make up` and a running agent)
	DEVON_SCENARIOS=1 uv run pytest -q -m scenario tests/scenarios -x

chaos-list: ## List injectable faults
	uv run devon-chaos list

reset: ## Restore the demo manifests to baseline
	uv run devon-chaos reset

barrage: ## Inject one fault per workload at once
	uv run devon-chaos barrage

shop: ## Add the second namespace (shop/) to the gitops repo (pushes to GITOPS_REPO)
	uv run devon-chaos add-shop

image: ## Build the agent image devon-agent:0.1.0
	docker build -t devon-agent:0.1.0 .

in-cluster: ## Run Devon inside the cluster, one release per namespace (demo, shop)
	./run.sh --in-cluster

RUNS ?= 1
eval: ## Measure Devon: every fault RUNS times through the real loop (pushes to GITOPS_REPO; needs a running agent)
	uv run python -m tests.eval.harness --runs $(RUNS) --approve

demo-video: ## Record the narrated end-to-end demo video (Windows + WSL; see DEMO.md). Start `make agent` first
	demo/record.sh
