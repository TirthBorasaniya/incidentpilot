#!/usr/bin/env bash
# Create the kind cluster and install the sandbox at the versions pinned in
# sandbox/k8s/versions.env. Tokens are read from the environment (.env), written only into
# Kubernetes Secrets and the agent kubeconfig, and never printed.
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck disable=SC1091
. sandbox/k8s/versions.env
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi
: "${MODEL_SERVER_ADMIN_TOKEN:?set MODEL_SERVER_ADMIN_TOKEN in .env}"
: "${INJECTOR_TOKEN:?set INJECTOR_TOKEN in .env}"
: "${EXECUTOR_TOKEN:?set EXECUTOR_TOKEN in .env}"
[ -s data/secrets/webhook_token ] || { echo "run 'make sandbox-secrets' first" >&2; exit 1; }

export KUBECONFIG="$PWD/.kube/config"
mkdir -p .kube .tmp data/agent data/faults

echo "== containers and clusters already present"
docker ps --format '{{.Names}}'
kind get clusters || true
if kind get clusters 2>/dev/null | grep -qvx "$CLUSTER_NAME"; then
  echo "another kind cluster is running; stop it first" >&2
  exit 1
fi
if docker ps --format '{{.Names}}' | grep -q '^incidentpilot-model-server'; then
  echo "the Compose sandbox is running; run 'make sandbox-down' first" >&2
  exit 1
fi

if ! kind get clusters 2>/dev/null | grep -qx "$CLUSTER_NAME"; then
  sed "s#__REPO_ROOT__#$PWD#g" sandbox/k8s/kind-config.yaml > .tmp/kind-config.yaml
  kind create cluster --name "$CLUSTER_NAME" --image "$KIND_NODE_IMAGE" \
    --config .tmp/kind-config.yaml --kubeconfig "$KUBECONFIG"
fi

docker build -t incidentpilot-sandbox:local -f sandbox/Dockerfile .
docker build -t incidentpilot-executor:local -f Dockerfile.executor .
kind load docker-image incidentpilot-sandbox:local incidentpilot-executor:local --name "$CLUSTER_NAME"

# monitoring first: it installs the CRDs that the sandbox ServiceMonitors and rules need
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
kubectl -n monitoring create secret generic webhook-token \
  --from-file=token=data/secrets/webhook_token --dry-run=client -o yaml | kubectl apply -f -
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null
helm repo update >/dev/null
helm upgrade --install kps prometheus-community/kube-prometheus-stack \
  --version "$KPS_CHART_VERSION" --namespace monitoring \
  -f sandbox/k8s/kube-prometheus-stack-values.yaml --wait --timeout 10m

kubectl apply -f sandbox/k8s/namespace.yaml
# process substitution keeps the values out of the process list
kubectl -n sandbox create secret generic sandbox-secrets \
  --from-env-file=<(printf 'MODEL_SERVER_ADMIN_TOKEN=%s\nINJECTOR_TOKEN=%s\nEXECUTOR_TOKEN=%s\n' \
    "$MODEL_SERVER_ADMIN_TOKEN" "$INJECTOR_TOKEN" "$EXECUTOR_TOKEN") \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -k sandbox/k8s
for deployment in redis redis-exporter toxiproxy pushgateway model-server feature-worker \
  drift-monitor traffic-gen fault-injector executor; do
  kubectl -n sandbox rollout status "deployment/$deployment" --timeout=240s
done

# the agent reads logs as its namespace-scoped service account, through the address of the control
# plane on the kind network
server="https://${CLUSTER_NAME}-control-plane:6443"
ca="$(kubectl config view --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')"
token="$(kubectl -n sandbox create token incidentpilot-agent --duration=24h)"
umask 077
cat > .kube/agent.kubeconfig <<KUBECONFIG_EOF
apiVersion: v1
kind: Config
clusters:
  - name: sandbox
    cluster: {server: ${server}, certificate-authority-data: ${ca}}
users:
  - name: incidentpilot-agent
    user: {token: ${token}}
contexts:
  - name: sandbox
    context: {cluster: sandbox, user: incidentpilot-agent, namespace: sandbox}
current-context: sandbox
KUBECONFIG_EOF

echo "Kubernetes sandbox is up. Start the agent with:"
echo "  docker compose -f docker-compose.yml -f sandbox/compose.k8s.yml up -d --build"
