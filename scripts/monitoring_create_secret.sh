#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
if [[ -z "${ALERTMANAGER_CLUSTER_TOKEN:-}" && -f "${repo_root}/.env.monitoring" ]]; then
  while IFS='=' read -r key value; do
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    value="${value%$'\r'}"
    if [[ "$value" == \"*\" && "$value" == *\" ]]; then
      value="${value:1:${#value}-2}"
    elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
      value="${value:1:${#value}-2}"
    fi
    if [[ "$key" == "ALERTMANAGER_CLUSTER_TOKEN" ]]; then
      ALERTMANAGER_CLUSTER_TOKEN="$value"
      break
    fi
  done <"${repo_root}/.env.monitoring"
fi

: "${ALERTMANAGER_CLUSTER_TOKEN:?Set ALERTMANAGER_CLUSTER_TOKEN in .env.monitoring or the environment before creating the monitoring Secret}"
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
kubectl -n monitoring create secret generic incident-webhook-token --from-literal="token=${ALERTMANAGER_CLUSTER_TOKEN}" --dry-run=client -o yaml | kubectl apply -f -
