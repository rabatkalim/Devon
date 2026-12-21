#!/usr/bin/env bash
# Write kubeconfigs for the agent's identities into .work/ (git-ignored).
# Uses KUBE_CONTEXT (default kind-devon) to reach the cluster.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
CTX=${KUBE_CONTEXT:-kind-devon}
mkdir -p "$ROOT/.work"
# --minify --flatten embeds the CA even when the kubeconfig points at a CA file (minikube etc.).
VIEW=(kubectl config view --raw --minify --flatten --context "$CTX")
SERVER=$("${VIEW[@]}" -o jsonpath='{.clusters[0].cluster.server}')
CA=$("${VIEW[@]}" -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
for sa in devon-agent devon-gate devon-actor devon-sim; do
  # devon-sim exists only once infra/rbac/sim.yaml is applied (SIMULATE=true).
  kubectl --context "$CTX" -n devon-system get serviceaccount "$sa" >/dev/null 2>&1 || { echo "    skip $sa (not in the cluster)"; continue; }
  TOKEN=$(kubectl --context "$CTX" -n devon-system create token "$sa" --duration=168h)
  if [ -n "$CA" ]; then CLUSTER="{server: $SERVER, certificate-authority-data: $CA}"; else CLUSTER="{server: $SERVER}"; fi
  cat > "$ROOT/.work/$sa.kubeconfig" <<KC
apiVersion: v1
kind: Config
clusters: [{name: devon, cluster: $CLUSTER}]
users: [{name: $sa, user: {token: $TOKEN}}]
contexts: [{name: $sa, context: {cluster: devon, user: $sa, namespace: demo}}]
current-context: $sa
KC
  chmod 600 "$ROOT/.work/$sa.kubeconfig"
  echo "    wrote .work/$sa.kubeconfig"
done
