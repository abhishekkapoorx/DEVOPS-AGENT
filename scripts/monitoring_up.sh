#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "${repo_root}"

monitoring_env_file="${repo_root}/.env.monitoring"
if [[ -z "${ALERTMANAGER_CLUSTER_TOKEN:-}" && -f "${monitoring_env_file}" ]]; then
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
  done <"${monitoring_env_file}"
fi

: "${ALERTMANAGER_CLUSTER_TOKEN:?Set ALERTMANAGER_CLUSTER_TOKEN in .env.monitoring or the environment before starting monitoring}"
export ALERTMANAGER_CLUSTER_TOKEN
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts --force-update
helm repo update
./scripts/monitoring_create_secret.sh

# The chart mounts this Secret for the Prometheus Operator's HTTPS endpoint,
# even when external admission webhooks are disabled.
if ! kubectl -n monitoring get secret monitoring-kube-prometheus-admission >/dev/null 2>&1; then
  cert_dir=$(mktemp -d)
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout "${cert_dir}/ca.key" \
    -out "${cert_dir}/ca.crt" \
    -days 3650 \
    -subj "/CN=monitoring-kube-prometheus-admission-ca" \
    -addext "basicConstraints=critical,CA:TRUE" >/dev/null 2>&1
  openssl req -newkey rsa:2048 -nodes \
    -keyout "${cert_dir}/server.key" \
    -out "${cert_dir}/server.csr" \
    -subj "/CN=monitoring-kube-prometheus-operator" \
    -addext "subjectAltName=DNS:monitoring-kube-prometheus-operator,DNS:monitoring-kube-prometheus-operator.monitoring,DNS:monitoring-kube-prometheus-operator.monitoring.svc" >/dev/null 2>&1
  cat >"${cert_dir}/server.ext" <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:monitoring-kube-prometheus-operator,DNS:monitoring-kube-prometheus-operator.monitoring,DNS:monitoring-kube-prometheus-operator.monitoring.svc
EOF
  openssl x509 -req \
    -in "${cert_dir}/server.csr" \
    -CA "${cert_dir}/ca.crt" \
    -CAkey "${cert_dir}/ca.key" \
    -CAcreateserial \
    -out "${cert_dir}/server.crt" \
    -days 3650 \
    -extfile "${cert_dir}/server.ext" >/dev/null 2>&1
  kubectl -n monitoring create secret generic monitoring-kube-prometheus-admission \
    --from-file=cert="${cert_dir}/server.crt" \
    --from-file=key="${cert_dir}/server.key" \
    --from-file=ca="${cert_dir}/ca.crt"
  rm -f "${cert_dir}/ca.key" "${cert_dir}/ca.crt" "${cert_dir}/server.key" \
    "${cert_dir}/server.csr" "${cert_dir}/server.crt" "${cert_dir}/server.ext" \
    "${cert_dir}/ca.srl"
  rmdir "${cert_dir}"
fi

helm upgrade --install monitoring prometheus-community/kube-prometheus-stack --version 68.4.0 --namespace monitoring --create-namespace --values deploy/monitoring/values.yaml --wait --timeout 10m
kubectl apply -f deploy/monitoring/prometheus-rules.yaml
kubectl apply -f deploy/monitoring/grafana-dashboard.yaml
kubectl apply -f deploy/monitoring/rbac-readonly.yaml
echo "Monitoring is ready. Alertmanager: localhost:9093; Grafana: localhost:3000 (admin/adminPass124)."
