#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "${repo_root}"

log_dir=$(mktemp -d)
pids=()

cleanup() {
  for pid in "${pids[@]:-}"; do
    kill "${pid}" 2>/dev/null || true
  done
  rm -f "${log_dir}"/*.log
  rmdir "${log_dir}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

start_forward() {
  local name=$1
  local namespace=$2
  local resource=$3
  local ports=$4

  kubectl -n "${namespace}" port-forward "${resource}" "${ports}" >"${log_dir}/${name}.log" 2>&1 &
  pids+=("$!")
}

kubectl -n monitoring get service monitoring-grafana >/dev/null
kubectl -n monitoring get service monitoring-kube-prometheus-prometheus >/dev/null
kubectl -n monitoring get service monitoring-kube-prometheus-alertmanager >/dev/null

start_forward grafana monitoring service/monitoring-grafana 3000:80
start_forward prometheus monitoring service/monitoring-kube-prometheus-prometheus 9090:9090
start_forward alertmanager monitoring service/monitoring-kube-prometheus-alertmanager 9093:9093

sleep 2

for entry in \
  "grafana:${pids[0]}" \
  "prometheus:${pids[1]}" \
  "alertmanager:${pids[2]}"; do
  name=${entry%%:*}
  pid=${entry#*:}
  if ! kill -0 "${pid}" 2>/dev/null; then
    echo "Port-forward failed for ${name}:"
    cat "${log_dir}/${name}.log"
    exit 1
  fi
done

echo "Monitoring port-forwards are running:"
echo "  Grafana:     http://localhost:3000"
echo "  Prometheus:  http://localhost:9090"
echo "  Alertmanager: http://localhost:9093"
echo "Press Ctrl+C to stop."

while true; do
  for entry in \
    "grafana:${pids[0]}" \
    "prometheus:${pids[1]}" \
    "alertmanager:${pids[2]}"; do
    name=${entry%%:*}
    pid=${entry#*:}
    if ! kill -0 "${pid}" 2>/dev/null; then
      echo "Port-forward stopped for ${name}:"
      cat "${log_dir}/${name}.log"
      exit 1
    fi
  done
  sleep 1
done
