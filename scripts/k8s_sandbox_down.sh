#!/usr/bin/env bash
# Delete the kind cluster and the agent kubeconfig written for it.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
. sandbox/k8s/versions.env
kind delete cluster --name "$CLUSTER_NAME"
rm -f .kube/agent.kubeconfig
