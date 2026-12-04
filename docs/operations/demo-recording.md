# Demo runbook: alert-triggered investigation on Online Boutique

This is a shot-by-shot plan for recording the demo. It uses the **real** path:

`failure injection → kube-state-metrics → Prometheus rule → Alertmanager → webhook → Postgres → worker → investigation report`

Not the fixture sender. The fixture sender is only a fallback (see the end).

## 0. What the demo must prove (narration spine)

1. Online Boutique runs in a local `kind` cluster, deployed with `skaffold`.
2. A pinned kube-prometheus-stack watches the same cluster; Alertmanager is wired to the agent webhook.
3. We break one thing (`checkoutservice` loses a required env var).
4. Prometheus fires `KubePodCrashLooping`; Alertmanager POSTs to `/webhook/alertmanager`.
5. The agent creates **one durable investigation**, gathers read-only evidence, and publishes a cited report.
6. We revert; the resolved alert closes the investigation.

Record the setup (steps 1–2) off-camera or time-lapse. The interesting part is steps 3–6.

## Fast startup

From the repository root in PowerShell, run:

```powershell
.\scripts\dev.ps1 setup
.\scripts\dev.ps1 demo-start
```

The launcher performs the backend, kind/Boutique, monitoring, and collector
startup described below, then opens the long-running collector and
port-forward terminals. On first use, sign in, register the cluster, download
the private values file, and enter the cluster-specific webhook token when
prompted. Keep those terminals open; use [the sequence guide](../sequence.md)
for injection, revert, and CLI commands. The detailed manual setup below is a
troubleshooting reference when not using the launcher.

The launcher saves the hidden token prompt to the ignored `.env.monitoring`
file. After rotating cluster credentials, run
`.\scripts\dev.ps1 monitoring-refresh` to update the Alertmanager Secret and
Helm release with the new token.

## 1–3. Manual pre-flight reference (launcher users can skip these sections)

Terminal A — cluster + boutique (PowerShell):

```powershell
cd D:\Projects\DEVOPS-AGENT\incident-investigation-lab
kind get clusters
# If demo-cluster is missing:
kind create cluster --config cluster-config.yaml
kubectl config use-context kind-demo-cluster
kubectl get nodes

cd demo-apps\microservices-demo
skaffold run --verbosity=info
kubectl get pods -n default
```

Notes:
- `skaffold run` must be run **from `demo-apps/microservices-demo`**, because `skaffold.yaml` lives there. Running it from the repo root makes Skaffold generate a throwaway config and fail.
- No `gcloud` login is needed. A stale `invalid_grant` line from the Google credential helper is a harmless cache warning.
- `src/paymentservice/Dockerfile` and `src/currencyservice/Dockerfile` already contain the `--nodedir=/usr/local` fix, so the native `pprof` build should succeed.
- Skaffold deploys into `default` (the Kustomize manifests declare no namespace). Use `NAMESPACE=default` for the scenario scripts — the lab README's `boutique` example is for a differently named namespace.
- The boutique frontend service is port 80 → container 8080, so use `kubectl port-forward svc/frontend 8081:80` and open `http://localhost:8081`. The lab README's `8000:8000` belongs to the other demo app. Host port 8000 is already taken by the backend API, so **do not** forward the frontend there.
- Skaffold builds both configs in `skaffold.yaml`: `app` (11 images) and `loadgenerator` (10 simulated users). The load generator arrives with the app, so there is traffic without a separate step.

Terminal B — backend (PowerShell):

```powershell
cd D:\Projects\DEVOPS-AGENT
# if .env does not exist:
Copy-Item .env.example .env
```

In `.env`, set at minimum: `OPENAI_API_KEY` (or your chosen provider key), `DEVOPS_AGENT_ACCESS_TOKEN_SECRET` (≥32 chars), `ENCRYPTION_KEY` (base64 of exactly 32 bytes, e.g. `openssl rand -base64 32`; required for website-created webhook credentials and Slack integration), and a model. Keep the cluster's `whsec_...` token in `.env.monitoring`, not `.env`. The API has no global webhook-token or system-traffic fallback.

```powershell
docker compose --env-file .env up --build -d
docker compose --env-file .env ps
docker compose --env-file .env logs -f api worker
```

**Run the collector locally for this demo.** The hosted worker does not read the cluster kubeconfig. Register `kind-demo-cluster` with namespace `default` in **Settings → Secrets & webhooks**, copy the cluster-specific Alertmanager token, and download the Helm values file. Do not store the token in `.env`. In Terminal C, enter the token only for the monitoring installation:

```bash
cd /d/Projects/DEVOPS-AGENT
read -rsp 'Cluster Alertmanager token: ' ALERTMANAGER_CLUSTER_TOKEN; export ALERTMANAGER_CLUSTER_TOKEN; echo
./scripts/monitoring_up.sh
unset ALERTMANAGER_CLUSTER_TOKEN
```

In Terminal D (PowerShell), run the collector source using the host kubeconfig and the downloaded private values file:

```powershell
cd D:\Projects\DEVOPS-AGENT
kubectl config current-context # expect kind-demo-cluster
.\.venv\Scripts\python.exe -m pip install -r requirements-collector.txt
.\.venv\Scripts\python.exe -m agent_collector.local_runner `
  --values "$HOME\Downloads\devops-agent-collector-kind-demo-cluster-values.yaml" `
  --kubeconfig "$HOME\.kube\config"
```

Keep Terminal D open while recording. The cluster status in Settings should show a recent **last seen** time. This is a demo-only host runner: access is limited by the host kubeconfig, not a Pod ServiceAccount. It does not need a GHCR image. Production installs use the in-cluster collector and namespace-scoped RBAC.

Terminal C — Git Bash (the monitoring scripts are bash):

```bash
cd /d/Projects/DEVOPS-AGENT
kubectl port-forward -n monitoring svc/monitoring-kube-prometheus-alertmanager 9093:9093
kubectl port-forward -n monitoring svc/monitoring-grafana 3000:80
# Grafana: http://localhost:3000 — admin / adminPass124
# Dashboard: "Incident Lab - Online Boutique" (kube-state-metrics signals)
```

`monitoring_up.sh` reads the cluster credential from `.env.monitoring`, installs the pinned `kube-prometheus-stack` chart, creates the Alertmanager token Secret and operator TLS Secret, then applies the Prometheus rules, Grafana dashboard, and a legacy read-only RBAC sample. The local host collector does not use that sample ServiceAccount. Grafana, Prometheus, Alertmanager, and kube-state-metrics are enabled; node-exporter is disabled. Alertmanager sends firing **and** resolved alerts to `http://host.docker.internal:8000/webhook/alertmanager` with the cluster-specific token mounted from the Secret. The API resolves this database-backed token to the registered tenant and cluster.

### The two monitoring stacks — do not mix them up

The repo contains two separate monitoring setups:

| | Lab UI stack | Investigation-lab / webhook stack (use this one) |
|---|---|---|
| Script | `incident-investigation-lab/demo-apps/kubernetes-demo/scripts/install-monitoring.ps1` | `scripts/monitoring_up.sh` (repo root) |
| Chart | unpinned `kube-prometheus-stack` | pinned `68.4.0` |
| Grafana | enabled (`admin` / `adminPass124`), Tempo + OTel collector, ingress at `:8080/grafana/` | enabled (`admin` / `adminPass124`), port-forward `:3000`, dashboard `Incident Lab - Online Boutique` |
| App scraped | `kubernetes-demo` services labeled `monitoring: enabled` | kube-state-metrics only; no boutique app metrics |
| Alert rules | none checked in | `deploy/monitoring/prometheus-rules.yaml` |
| Alertmanager webhook | none configured | `http://host.docker.internal:8000/webhook/alertmanager` |

The lab UI stack is a nice separate visualization demo for the three-service Python app, but its Alertmanager has **no receiver** and therefore cannot trigger the agent. For the boutique investigation demo, use the root `scripts/monitoring_up.sh` only. If you want a Prometheus UI shot, port-forward the root stack's service:

```bash
kubectl port-forward -n monitoring svc/monitoring-kube-prometheus-prometheus 9090:9090
# rules: http://localhost:9090/api/v1/rules ; live alerts: http://localhost:9090/api/v1/alerts
```

## 2. Register the cluster and Alertmanager identity (manual path)

1. Open `http://127.0.0.1:8000`, sign up / sign in.
2. **Settings → Secrets & webhooks** → register `kind-demo-cluster` with namespace `default`. Copy the cluster-specific Alertmanager token (`whsec_...`) and download the private collector Helm values file.
3. Keep the cluster token in `.env.monitoring`, not `.env`. Run `scripts/monitoring_up.sh` after rotating a cluster credential so the Alertmanager Secret is refreshed.
4. Optional but recommended for the closing shot: **Settings → Integrations → Slack**, add a user-owned Slack destination (`https://hooks.slack.com/services/...`) so the briefing lands in a channel. `SLACK_WEBHOOK_URL` as an env var is deliberately not supported.

For this local demo, start the repository-source collector in Terminal D with
`python -m agent_collector.local_runner --values <downloaded-values.yaml>
--kubeconfig "$HOME\.kube\config"`. It avoids GHCR and uses the host
kubeconfig; production deployment runs the collector inside the cluster with
its generated namespace-scoped ServiceAccount and RBAC. The detailed command
and CLI prompt flow are in [docs/sequence.md](../sequence.md).

## 3. Capture the healthy baseline (manual path)

```bash
cd /d/Projects/DEVOPS-AGENT/incident-investigation-lab
export NAMESPACE=default
./scenarios/run.sh snapshot
./scenarios/run.sh status     # expect: No active scenarios
kubectl --context kind-demo-cluster -n default get deployments
```

The snapshot writes sanitized JSON (`.yaml` extension) into `scenarios/baseline/`. Revert depends on it.

## 4. Live recording — shot list

| Time | Shot | Action / command | What to say |
|---|---|---|---|
| 0:00–0:30 | Architecture diagram or terminals A–D | — | "Boutique and a local source collector use kind; Alertmanager sends a cluster-bound alert to the API; the worker analyzes evidence read-only." |
| 0:30–1:00 | Terminal A | `kubectl -n default get pods` | "All services healthy, load generator driving traffic." |
| 1:00–1:30 | Browser :8081 | Show storefront | "Real user-facing app, not a mock." |
| 1:30–2:00 | PowerShell | `.\scripts\dev.ps1 inject -Scenario 01-crashloop-missing-env` | "One reversible change: remove `PRODUCT_CATALOG_SERVICE_ADDR` from checkoutservice." |
| 2:00–2:30 | Terminal A → Grafana :3000 | `kubectl -n default get pods -l app=checkoutservice`; `kubectl -n default logs deploy/checkoutservice --tail=40`; open **Incident Lab - Online Boutique** | "CrashLoopBackOff, startup panic naming the missing env var — and the same signal appears live in Grafana." |
| 2:30–3:30 | Prometheus :9090 → Alertmanager :9093 | `curl -s http://localhost:9090/api/v1/alerts | jq '.data.alerts[].labels.alertname'`; then show Alertmanager `/#/alerts`, `KubePodCrashLooping`, `namespace=default` | "kube-state-metrics → 15 s rule evaluation, `for: 30 s`, group_wait 10 s — alert fires." Note: this takes ~45–75 s; start the injection before the segment or cut the wait. |
| 3:30–3:45 | Terminal B | `docker compose --env-file .env logs -f api worker` | "Webhook accepted → 202 → investigation persisted → worker queues a collector job." Audit events include `investigation_created`, `investigation_claimed`, and `collector_job_created`. |
| 3:45–4:00 | Terminal D | Watch the local collector output | "The local source collector polls, reads the failing pod and submits its bounded evidence; the API accepts the result with HTTP 202." |
| 4:00–4:30 | Browser :8000/investigations | Open the newest investigation | "Six collector sources, evidence IDs, and grounded hypotheses; the report says exactly what the pod logs and events showed." |
| 4:30–5:00 | Slack (if configured) | Show the briefing | "Same findings posted to Slack. Read-only: no remediation attempted." |
| 5:00–5:20 | Terminal A | `kubectl -n default get events --sort-by=.lastTimestamp | Select-Object -Last 20` | "Optional: compare the source cluster events with the evidence captured in the report." |
| 5:20–5:45 | PowerShell | `.\scripts\dev.ps1 revert -Scenario 01-crashloop-missing-env`; `.\scripts\dev.ps1 scenario-status` | "Revert restores the saved Deployment and waits for rollout." |
| 5:45–6:00 | Alertmanager UI | Resolved state | "send_resolved closes the investigation." |

## 5. Verification commands (keep these in the speaker notes)

Alertmanager API:

```bash
curl -s http://127.0.0.1:9093/api/v2/alerts | jq '.[] | select(.labels.alertname=="KubePodCrashLooping") | {status, labels, annotations}'
```

Database (worker-owned state, useful when the UI is not showing `system`-owned rows):

```powershell
docker compose --env-file .env exec -T postgres psql -U devops -d devops_agent -c "select id, alertname, status, namespace, workload, occurrence_count, created_at from investigations order by created_at desc limit 5;"
docker compose --env-file .env exec -T postgres psql -U devops -d devops_agent -c "select ts, actor, action, object_id from audit_log where object_type='investigation' order by ts desc limit 10;"
docker compose --env-file .env exec -T postgres psql -U devops -d devops_agent -c "select investigation_id, source, summary, fetched_at from investigation_evidence order by fetched_at desc limit 10;"
docker compose --env-file .env exec -T postgres psql -U devops -d devops_agent -c "select investigation_id, model, outcome, tokens_in, tokens_out, cost_usd from investigation_runs order by created_at desc limit 5;"
```

HTTP endpoints: `GET /investigations` (HTML), `GET /investigations/{id}` (HTML), `GET /v1/investigations` (JSON, requires auth). There is no CLI command for investigations and no downloadable report file; the browser page is the report.

Alternative scenarios if you want a different story:
- `04-service-selector-mismatch` → `ServiceNoEndpoints`, shows "pods are healthy but Service has zero endpoints".
- `08-dependency-down-redis-scaled-zero` → `ServiceNoEndpoints`, the cross-service dependency case.
- `02-oomkilled-low-memory-limit` → `KubeContainerOOMKilled`.

Scenario `05-latency-extra-latency-env` is **fixture-only**: there is no stable latency metric scraped in this demo, so it will not fire a live alert.

## 6. Recording gotchas

- **Slow/throttled registries (observed on this machine)**: `helm repo add/update` can time out for 10 minutes even though `curl` reaches the index. Two mitigations are already baked in: `deploy/monitoring/values.yaml` disables the Prometheus Operator admission webhook and its certgen patch Job (`prometheusOperator.admissionWebhooks.enabled=false`, `...patch.enabled=false`), which otherwise blocks install on a stuck `kube-webhook-certgen` pull. If kind still stalls, pre-pull the six required images on the host and load them into the cluster before installing:
  ```bash
  # from the repo root, with kind-demo-cluster as current context
  for img in \
    docker.io/grafana/grafana:11.4.0 \
    quay.io/kiwigrid/k8s-sidecar:1.28.0 \
    quay.io/prometheus-operator/prometheus-operator:v0.79.2 \
    quay.io/prometheus/alertmanager:v0.28.0 \
    quay.io/prometheus/prometheus:v3.1.0 \
    registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.14.0; do
    docker pull "$img" && kind load docker-image "$img" --name demo-cluster
  done
  ```
  Then rerun `.\scripts\dev.ps1 demo-start`. If a prior attempt left a failed release, clean it first with `helm uninstall monitoring -n monitoring --no-hooks` and delete any leftover `monitoring-kube-prometheus-admission-create` Job.
- **Silent gap after injection**: the rules use `interval: 15s`, `for: 30s`, `group_wait: 10s`. Start the injection before the camera is on the Alertmanager tab, or cut the dead air.
- **Deduplication**: `DEDUP_COOLDOWN_SECONDS=300`. Re-running the same fingerprint within 5 minutes of resolution reopens the same investigation instead of creating a new one. For a clean retake, bump the cooldown, change the alert labels, or wait it out.
- **Exact duplicate deliveries** are idempotent (`delivery_key`); do not expect a new row from resending the identical fixture.
- **Cluster association**: use the active cluster-specific `whsec_...` credential in Alertmanager. A generic user webhook secret has no cluster association, so it cannot create collector jobs for Kubernetes evidence.
- **No LLM key / verifier drops all claims**: the worker still completes as `completed_degraded` and posts the deterministic context pack. This is a feature — mention the graceful fallback rather than treating it as a failure.
- **`scripts/validate_live.sh`** is not runnable as-is on this Compose setup: Compose does not publish Postgres on 5432, so the script's `psql $DATABASE_URL` will fail. Use the `docker compose exec postgres psql` commands above.
- **Cleanup after the take**: run `.\scripts\dev.ps1 demo-stop`; it prompts you to stop the collector/port-forward terminals, reverts active scenarios, and stops Compose while retaining the kind cluster and monitoring release for the next run.

## 6b. Implementation reality — what you can honestly claim

- `alertmanager-webhook-spec.md` is **stale**: it calls ingestion a placeholder. The current code implements dedup, durable queue, worker, six read-only Kubernetes collectors, verifier, Slack and the report UI. Claim the implemented pipeline, not the spec.
- The webhook → ingestion handoff is a FastAPI in-process `BackgroundTask` (the raw webhook is committed first). The durable queue starts at the `investigations` row. Do not describe a message broker.
- LLM analysis is optional. With no provider key, or when the verifier keeps zero claims, the worker records `completed_degraded` with a deterministic, evidence-citing context pack. This is the designed fallback; show it rather than hiding it.
- Read-only means read-only: the production collector has no write/exec or Secret-read RBAC. The local demo runner uses the host kubeconfig, so use only the disposable kind cluster and do not grant it broader host access than needed. No remediation is attempted. Check `investigation_evidence` and the collector result before claiming evidence was collected.
- Collectors need `namespace` and workload/pod labels. All live rules populate them; hand-written fixture payloads must too.
- Fixture payloads must use `"version": "4"` as a **string**; numeric `4` is rejected with 422.

## 7. Fallback if live Alertmanager delivery fails

Send a scenario fixture directly to the webhook (Git Bash, from repo root):

```bash
WEBHOOK_URL=http://127.0.0.1:8000 ALERTMANAGER_CLUSTER_TOKEN='<token>' \
  ./scripts/send_fixture.sh incident-investigation-lab/scenarios/01-crashloop-missing-env/alert_fixture.json
```

The checked-in fixtures target `default`, matching the live cluster. Their pod names are representative; collectors fall back to a current workload pod when a fixture refers to a stale pod name. The live path (steps 3–5) gets namespace and pod labels directly from Prometheus.
