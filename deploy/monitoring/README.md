# Kind monitoring stack

This deployment uses the pinned `prometheus-community/kube-prometheus-stack` Helm chart (`68.4.0`) with node-exporter disabled. Prometheus, Alertmanager, Grafana, and kube-state-metrics are enabled with small resource limits for a laptop kind cluster. Grafana is included so failure scenarios can be watched live; its demo password is `adminPass124` (`admin` user), set in `values.yaml`.

The API and worker run in Docker Compose on the host. Alertmanager runs inside kind and reaches the host API through `host.docker.internal:8000`. On Linux kind installations where that hostname is unavailable, replace the webhook URL with the Docker gateway address.

## Start

Keep `WEBHOOK_TOKEN` blank in the root `.env` so the API does not treat the
cluster credential as a global/system token. Enter the cluster-specific
website-issued `whsec_...` token in the shell that runs the monitoring setup.
The monitoring scripts use it only to create the Alertmanager Kubernetes
Secret.

```bash
./scripts/monitoring_up.sh
```

The Secret is created from `WEBHOOK_TOKEN`; it is never placed in the Alertmanager ConfigMap or values file. Alertmanager mounts it through `alertmanagerSpec.secrets` and reads the token from a file.

Start all monitoring port-forwards in one terminal:

```bash
./scripts/monitoring_port_forward.sh
# or: make monitoring-port-forward
```

The script forwards Grafana to `http://localhost:3000` (admin / `adminPass124`),
Prometheus to `http://localhost:9090`, and Alertmanager to
`http://localhost:9093`. Press Ctrl+C to stop all forwards.

Rules cover CrashLoopBackOff, OOMKilled, image pull failures, no endpoints, pod readiness, deployment replica mismatch, and Redis dependency loss. The latency scenario is fixture-only because the demo does not expose a stable latency metric for this agent to scrape.

Demo `for` durations are 30 seconds. Production alerting should use longer durations and environment-specific thresholds.

## Validation

```bash
./scripts/validate_live.sh 01-crashloop-missing-env
./scripts/validate_live.sh all
```

The live script requires `kubectl`, `curl`, `psql`, a reachable kind cluster, a running API/worker, and a port-forwarded Alertmanager. It is intentionally not a CI test.

For the local end-to-end demo, run the repository-source collector on the host
with the private values file from Settings and the host kubeconfig. See
[`docs/sequence.md`](../../docs/sequence.md) for the collector command and CLI
prompts. No cluster kubeconfig is mounted into the backend worker. Production
collector deployments run in-cluster with generated namespace-scoped
ServiceAccounts and read-only RBAC. The current `monitoring_up.sh` still applies
`rbac-readonly.yaml` as a legacy demo sample; the local collector does not use
that ServiceAccount. Avoid treating this cluster-wide sample as the production
collector's generated namespace-scoped permissions.
