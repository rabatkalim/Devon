#!/usr/bin/env bash
# Spin up all of Devon on the Kubernetes cluster you're connected to, then run the agent.
#
#   ./run.sh               deploy everything to the current kubectl context, then start the agent
#   ./run.sh --no-agent    deploy only
#
# Works with kind, minikube or any cluster your kubectl can reach. Settings come from .env
# (see .env.example); KUBE_CONTEXT picks the context, default the current one.
# Safe to re-run: every step is idempotent.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
cd "$ROOT"

RUN_AGENT=1
for arg in "$@"; do
  case "$arg" in
    --no-agent) RUN_AGENT=0 ;;
    -h|--help) sed -n 2,9p "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

[ -f .env ] || { echo "no .env: run  cp .env.example .env  and fill it in (see the TODO list in README.md)" >&2; exit 1; }
set -a; . ./.env; set +a

GITOPS_REPO=${GITOPS_REPO:-rabatkalim/devon-gitops}
GITOPS_REPO_URL=${GITOPS_REPO_URL:-https://github.com/$GITOPS_REPO.git}
AGENT_PORT=${AGENT_PORT:-8088}
CTX=${KUBE_CONTEXT:-$(kubectl config current-context 2>/dev/null || true)}
export KUBE_CONTEXT=$CTX
ARGOCD_VERSION=v3.3.18
KPS_VERSION=93.2.2
KUBECONFORM_VERSION=v0.6.7
IMAGES=(devon-demo:1.0.0 devon-demo:1.1.0 redis:7.2.0)
k() { kubectl --context "$CTX" "$@"; }
step() { echo; echo "==> $*"; }
warn() { echo "    WARNING: $*" >&2; }

step "preflight"
for bin in kubectl helm docker uv curl; do
  command -v "$bin" >/dev/null || { echo "missing tool: $bin" >&2; exit 1; }
done
[ -n "$CTX" ] || { echo "no kubectl context: connect to a cluster or set KUBE_CONTEXT" >&2; exit 1; }
k cluster-info >/dev/null 2>&1 || { echo "cannot reach cluster for context '$CTX'" >&2; exit 1; }
echo "    context   $CTX"
echo "    gitops    $GITOPS_REPO_URL"
[ -n "${GITHUB_TOKEN:-}" ] || warn "GITHUB_TOKEN is empty: ArgoCD can't read the private gitops repo and the agent can't open PRs"
[ -n "${LLM_API_KEY:-}" ] || warn "LLM_API_KEY is empty: detection works, investigations will fail"

step "python dependencies and validation tools"
uv sync -q --python 3.12
if [ ! -x .work/bin/kubeconform ]; then
  mkdir -p .work/bin
  curl -sSL "https://github.com/yannh/kubeconform/releases/download/$KUBECONFORM_VERSION/kubeconform-linux-amd64.tar.gz" \
    | tar -xz -C .work/bin kubeconform
fi

step "images"
# Rebuild when demo-app/ changed since the image was built (the hash is stored as an image label).
APP_HASH=$(cat demo-app/Dockerfile demo-app/app.py | sha256sum | cut -c1-12)
build_demo() {
  local tag=$1; shift
  local have
  have=$(docker image inspect -f '{{index .Config.Labels "devon.app-hash"}}' "$tag" 2>/dev/null || true)
  [ "$have" = "$APP_HASH" ] || docker build -q --label "devon.app-hash=$APP_HASH" -t "$tag" "$@" demo-app >/dev/null
}
build_demo devon-demo:1.0.0 --build-arg APP_VERSION=1.0.0
build_demo devon-demo:1.1.0 --build-arg APP_VERSION=1.1.0 --build-arg BUGGY=1
docker image inspect redis:7.2.0 >/dev/null 2>&1 || docker pull -q redis:7.2.0
PLATFORM=$(docker version -f '{{.Server.Os}}/{{.Server.Arch}}')
if [[ "$CTX" == kind-* ]] && command -v kind >/dev/null; then
  KIND_NAME=${CTX#kind-}
  # `kind load` fails on multi-platform images from Docker's containerd store; import one platform instead.
  for node in $(kind get nodes --name "$KIND_NAME"); do
    for img in "${IMAGES[@]}"; do
      docker save --platform "$PLATFORM" "$img" | docker exec -i "$node" ctr -n k8s.io images import --digests --snapshotter=overlayfs - >/dev/null
    done
  done
  echo "    loaded into kind cluster $KIND_NAME"
elif [[ "$CTX" == minikube* ]] && command -v minikube >/dev/null; then
  for img in "${IMAGES[@]}"; do minikube -p "$CTX" image load "$img"; done
  echo "    loaded into minikube"
else
  warn "not kind or minikube: make sure the nodes can pull ${IMAGES[*]} (push them to a registry they use)"
fi

step "storage (allow volume expansion where supported)"
SC=$(k get storageclass -o jsonpath='{.items[?(@.metadata.annotations.storageclass\.kubernetes\.io/is-default-class=="true")].metadata.name}' 2>/dev/null || true)
[ -n "$SC" ] && k patch storageclass "$SC" -p '{"allowVolumeExpansion": true}' >/dev/null 2>&1 || true

step "prometheus + alertmanager"
if [ -z "${AGENT_WEBHOOK:-}" ]; then
  if [[ "$CTX" == kind-* ]]; then
    # Pods reach the host (where the agent runs) through the kind docker network's gateway.
    HOST_IP=$(docker network inspect kind -f '{{range .IPAM.Config}}{{if .Gateway}}{{.Gateway}} {{end}}{{end}}' | tr ' ' '\n' | grep -E '^[0-9.]+$' | head -1)
  elif [[ "$CTX" == minikube* ]] && command -v minikube >/dev/null; then
    HOST_IP=$(minikube -p "$CTX" ssh -- grep host.minikube.internal /etc/hosts | awk '{print $1}' | tr -d '\r')
  else
    HOST_IP=$(hostname -I | awk '{print $1}')
  fi
  AGENT_WEBHOOK="http://${HOST_IP}:${AGENT_PORT}/alerts"
fi
echo "    alert webhook -> $AGENT_WEBHOOK  (override with AGENT_WEBHOOK)"
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null 2>&1 || true
helm repo update prometheus-community >/dev/null
mkdir -p .work
sed "s#AGENT_WEBHOOK#${AGENT_WEBHOOK}#" infra/prometheus-values.yaml > .work/prometheus-values.yaml
helm --kube-context "$CTX" upgrade --install kps prometheus-community/kube-prometheus-stack \
  --version "$KPS_VERSION" -n monitoring --create-namespace -f .work/prometheus-values.yaml --wait --timeout 10m >/dev/null

step "argocd"
k create namespace argocd --dry-run=client -o yaml | k apply -f - >/dev/null
k apply -n argocd --server-side --force-conflicts \
  -f "https://raw.githubusercontent.com/argoproj/argo-cd/${ARGOCD_VERSION}/manifests/install.yaml" >/dev/null
# Poll git every 20s instead of 3 min, so fixes land quickly.
k -n argocd patch configmap argocd-cm --type merge -p '{"data":{"timeout.reconciliation":"20s"}}' >/dev/null
k -n argocd patch svc argocd-server -p '{"spec":{"type":"NodePort","ports":[{"name":"https","port":443,"targetPort":8080,"nodePort":30443}]}}' >/dev/null
k -n argocd rollout restart deploy/argocd-repo-server statefulset/argocd-application-controller >/dev/null
k -n argocd rollout status deploy/argocd-server --timeout=5m >/dev/null
k -n argocd rollout status statefulset/argocd-application-controller --timeout=5m >/dev/null

step "gitops repo credentials for argocd"
if [ -n "${GITHUB_TOKEN:-}" ]; then
  k -n argocd create secret generic devon-gitops-repo --dry-run=client -o yaml \
    --from-literal=type=git --from-literal=url="$GITOPS_REPO_URL" \
    --from-literal=username=x-access-token --from-literal=password="$GITHUB_TOKEN" \
    | k label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | k apply -f - >/dev/null
  echo "    done"
else
  warn "skipped (no GITHUB_TOKEN): only a public repo will sync"
fi

step "agent identities + demo application"
k apply -f infra/rbac/agent.yaml >/dev/null 2>&1 || true   # the demo namespace may not exist yet
sed "s#GITOPS_REPO_URL#${GITOPS_REPO_URL}#" infra/argocd/app.yaml | k apply -f - >/dev/null
for _ in $(seq 1 60); do k get ns demo >/dev/null 2>&1 && break; sleep 5; done
k get ns demo >/dev/null 2>&1 || { echo "ArgoCD never created namespace demo: check the repo URL and token (kubectl -n argocd get applications demo -o yaml)" >&2; exit 1; }
k apply -f infra/rbac/agent.yaml >/dev/null
KUBE_CONTEXT="$CTX" infra/kubeconfigs.sh
for _ in $(seq 1 60); do k -n demo get deploy/api deploy/frontend >/dev/null 2>&1 && break; sleep 5; done
k -n demo rollout status deploy/api --timeout=5m
k -n demo rollout status deploy/frontend --timeout=5m

step "local access"
# kind clusters made by `make up` map these ports already; anywhere else, port-forward.
PF_PIDS=()
cleanup() { for p in "${PF_PIDS[@]}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT
forward() {  # local-port namespace service remote-port
  if curl -sk -o /dev/null --max-time 2 "http://localhost:$1/" || curl -sk -o /dev/null --max-time 2 "https://localhost:$1/"; then
    echo "    localhost:$1 already reachable ($3)"
  else
    k -n "$2" port-forward "svc/$3" "$1:$4" >/dev/null 2>&1 &
    PF_PIDS+=($!)
    echo "    localhost:$1 -> $2/$3:$4 (port-forward)"
  fi
}
forward 9090 monitoring kps-kube-prometheus-stack-prometheus 9090
forward 9093 monitoring kps-kube-prometheus-stack-alertmanager 9093
forward 8000 demo frontend 80
forward 8443 argocd argocd-server 443
sleep 2

ARGO_PW=$(k -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' 2>/dev/null | base64 -d || true)
echo
echo "Ready on $CTX."
echo "  frontend      http://localhost:8000"
echo "  prometheus    http://localhost:9090"
echo "  alertmanager  http://localhost:9093"
echo "  argocd        https://localhost:8443  (admin / ${ARGO_PW:-see argocd-initial-admin-secret})"
echo "  scoreboard    http://localhost:${AGENT_PORT}  (once the agent runs)"
[ "$CTX" = "kind-devon" ] || echo "  chaos tools   put KUBE_CONTEXT=$CTX in .env so devon-chaos targets this cluster"

if [ "$RUN_AGENT" = 1 ]; then
  step "agent (Ctrl-C to stop; port-forwards stop with it)"
  uv run devon-agent
elif [ "${#PF_PIDS[@]}" -gt 0 ]; then
  echo
  echo "Port-forwards stop when this script exits. Keep them with: ./run.sh (it runs the agent in the foreground)."
fi
