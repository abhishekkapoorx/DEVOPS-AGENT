#!/usr/bin/env bash
set -euo pipefail

fixture_path=${1:?usage: scripts/send_fixture.sh <path>}
webhook_url=${WEBHOOK_URL:-http://127.0.0.1:8000}
headers=(-H 'Content-Type: application/json')
: "${ALERTMANAGER_CLUSTER_TOKEN:?Set ALERTMANAGER_CLUSTER_TOKEN from .env.monitoring}"
headers+=(-H "Authorization: Bearer ${ALERTMANAGER_CLUSTER_TOKEN}")

curl --fail-with-body --silent --show-error \
  --request POST \
  "${headers[@]}" \
  --data-binary "@${fixture_path}" \
  "${webhook_url%/}/webhook/alertmanager"
