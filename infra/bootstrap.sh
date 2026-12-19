#!/usr/bin/env bash
# `make up`: create the kind cluster `devon` (with host port mappings), then deploy everything
# onto it with run.sh. Idempotent: safe to re-run. To use a cluster you already have, run ./run.sh.
set -euo pipefail
cd "$(dirname "$0")"
kind get clusters | grep -qx devon || kind create cluster --config kind.yaml
KUBE_CONTEXT=kind-devon exec ../run.sh --no-agent
