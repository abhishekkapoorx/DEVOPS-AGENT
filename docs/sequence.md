# Demo command sequence (Online Boutique → investigation)

Copy-pasteable commands in the exact order to run them. For the narration and timing, see `docs/operations/demo-recording.md`.

## Terminal legend

| Terminal | Shell | Purpose |
|---|---|---|
| **A** | PowerShell | kind cluster, boutique, kubectl |
| **B** | PowerShell | backend API + worker (Docker Compose) |
| **C** | Git Bash | monitoring scripts, scenario runner |

Ports: **8081** boutique storefront · **8000** backend API/UI · **9090** Prometheus · **9093** Alertmanager · **3000** Grafana.

---

## Phase 0 — pre-record: cluster + boutique (Terminal A)

```powershell
cd D:\Projects\DEVOPS-AGENT\incident-investigation-lab
kind get clusters
# if demo-cluster is missing:
kind create cluster --config cluster-config.yaml
kubectl config use-context kind-demo-cluster
kubectl get nodes

cd demo-apps\microservices-demo
skaffold run --verbosity=info
kubectl -n default get pods
```

Notes: run `skaffold` from `demo-apps/microservices-demo` (that's where `skaffold.yaml` lives). No `gcloud` login needed. First build can take ~20 min — pre-build before recording.

---

## Phase 1 — pre-record: backend (Terminal B)

```powershell
cd D:\Projects\DEVOPS-AGENT
Copy-Item .env.example .env                 # skip if .env already exists
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Put that value in `DEVOPS_AGENT_ACCESS_TOKEN_SECRET`. Also set a provider key and `ENCRYPTION_KEY` (base64 of 32 bytes: `openssl rand -base64 32`). Set `WEBHOOK_TOKEN` after creating the website webhook credential in the next phase; Compose keeps this monitoring token out of the API's shared-token configuration.

```powershell
docker compose --env-file .env up --build -d
docker compose --env-file .env ps
```

---

## Phase 2 — pre-record: webhook secret (browser, :8000)

1. Open `http://127.0.0.1:8000`, sign up / sign in.
2. **Settings → Secrets & webhooks** → create a webhook secret. Copy the `whsec_...` token (shown once) and note the endpoint `http://127.0.0.1:8000/webhook/alertmanager`.
3. Optional: **Settings → Integrations → Slack** → add `https://hooks.slack.com/services/...`.

Set the `WEBHOOK_TOKEN` key in the root `.env` to that `whsec_...` value. In this repo it configures Alertmanager; Compose does not pass it to the API as a global shared token, so the API can map it to your signed-in account.

---

## Phase 3 — pre-record: monitoring stack (Terminal C, Git Bash)

```bash
cd /d/Projects/DEVOPS-AGENT
# The script reads the website-generated WEBHOOK_TOKEN from the root .env.
# An exported WEBHOOK_TOKEN takes precedence.
make monitoring-up
```

This installs pinned `kube-prometheus-stack 68.4.0` (Grafana enabled), creates the required operator TLS Secret, and applies `prometheus-rules.yaml`, the Grafana dashboard, and read-only RBAC.

If `helm repo add/update` times out (slow registry on this machine), see the workaround in `docs/operations/demo-recording.md` §6. Start the frontend port-forward in one terminal and the three monitoring port-forwards together in another:

```bash
make app-port-fwd
```

```bash
make monitoring-port-fwd
```

The script forwards Prometheus to `localhost:9090`, Alertmanager to `localhost:9093`, and Grafana to `localhost:3000`. Press Ctrl+C in that terminal to stop all three monitoring forwards.

Grafana: `http://localhost:3000` → user `admin`, password `adminPass124` → dashboard **Incident Lab - Online Boutique**.

---

## Phase 4 — pre-record: worker cluster access + baseline

Worker needs a kubeconfig mount or the report will have no evidence. PowerShell (Terminal B):

```powershell
cd D:\Projects\DEVOPS-AGENT
kubectl config use-context kind-demo-cluster
kubectl config view --raw --flatten |
  ForEach-Object {
    if ($_ -match '^(\s*)certificate-authority-data:\s*.*$') {
      $matches[1] + 'insecure-skip-tls-verify: true'
    } elseif ($_ -match 'https://127\.0\.0\.1:') {
      $_ -replace 'https://127\.0\.0\.1:', 'https://host.docker.internal:'
    } else {
      $_
    }
  } |
  Set-Content kubeconfig-demo.yaml
```

Create `compose.demo.yaml` (do not commit the generated kubeconfig):

```yaml
services:
  worker:
    volumes:
      - ./kubeconfig-demo.yaml:/root/.kube/config:ro
```

Restart with the override:

```powershell
docker compose -f compose.yaml -f compose.demo.yaml --env-file .env up --build -d
```

Baseline snapshot (Terminal C):

```bash
cd /d/Projects/DEVOPS-AGENT
export NAMESPACE=default
make scenario-snapshot
make scenario-status               # expect: No active scenarios
```

---

## Phase 5 — LIVE: recording order

### 1. Healthy state (Terminal A)
```powershell
kubectl -n default get pods
```

### 2. Real app (browser :8081)
Open `http://localhost:8081`.

### 3. Inject the failure (Terminal C)
```bash
export NAMESPACE=default
make scenario-inject
```
In the scenario menu, choose **Test one scenario**, then select `01-crashloop-missing-env`.

### 4. Show the failure + Grafana (Terminal A → browser :3000)
```powershell
kubectl -n default get pods -l app=checkoutservice
kubectl -n default logs deploy/checkoutservice --tail=40
```
Open Grafana → **Incident Lab - Online Boutique**.

### 5. Show the alert firing (browser :9090 / :9093)
```bash
curl -s http://localhost:9090/api/v1/alerts | jq '.data.alerts[].labels.alertname'
curl -s http://localhost:9093/api/v2/alerts | jq '.[] | select(.labels.alertname=="KubePodCrashLooping") | {status,labels}'
```
Alertmanager UI: `http://localhost:9093/#/alerts`. Allow ~45–75 s after injection.

### 6. Show webhook → investigation (Terminal B)
```powershell
docker compose -f compose.yaml -f compose.demo.yaml --env-file .env logs -f api worker
```

### 7. Show the report (browser :8000)
`http://127.0.0.1:8000/investigations` → open the newest investigation.

### 8. Slack (if configured)
Show the briefing in the channel.

### 9. Optional raw signals (Terminal A)
```powershell
kubectl -n default get events --sort-by=.lastTimestamp | tail -20
```

### 10. Revert (Terminal C)
```bash
make scenario-revert
make scenario-status
```
In the scenario menu, choose **Reset one scenario**, then select `01-crashloop-missing-env`.

### 11. Resolution (browser :9093)
Alertmanager shows `KubePodCrashLooping` as resolved.

---

## Phase 6 — verification (speaker notes)

```bash
curl -s http://localhost:9093/api/v2/alerts | jq '.[] | select(.labels.alertname=="KubePodCrashLooping") | {status, labels, annotations}'
```

```powershell
docker compose --env-file .env exec -T postgres psql -U devops -d devops_agent -c "select id, alertname, status, namespace, workload, occurrence_count, created_at from investigations order by created_at desc limit 5;"
docker compose --env-file .env exec -T postgres psql -U devops -d devops_agent -c "select ts, actor, action, object_id from audit_log where object_type='investigation' order by ts desc limit 10;"
docker compose --env-file .env exec -T postgres psql -U devops -d devops_agent -c "select investigation_id, source, summary, fetched_at from investigation_evidence order by fetched_at desc limit 10;"
docker compose --env-file .env exec -T postgres psql -U devops -d devops_agent -c "select investigation_id, model, outcome, tokens_in, tokens_out, cost_usd from investigation_runs order by created_at desc limit 5;"
```

`GET /investigations` (HTML), `GET /investigations/{id}` (HTML), `GET /v1/investigations` (JSON, auth required). No CLI command and no downloadable report file exist.

---

## Phase 7 — cleanup

```bash
# Terminal C
cd /d/Projects/DEVOPS-AGENT
make scenario-reset-all
make monitoring-down
```

```powershell
# Terminal B
cd D:\Projects\DEVOPS-AGENT
docker compose -f compose.yaml -f compose.demo.yaml --env-file .env down
```
Stop all `kubectl port-forward` processes with Ctrl+C.

---

## Fallback — fire a fixture instead of a live alert

Only if live Alertmanager delivery is too slow/flaky. The checked-in fixtures target the demo's `default` namespace and use representative pod names; collectors resolve a replacement pod by workload if that name is stale.

```bash
cd /d/Projects/DEVOPS-AGENT
WEBHOOK_URL=http://127.0.0.1:8000 WEBHOOK_TOKEN='<whsec_ token>' \
  ./scripts/send_fixture.sh incident-investigation-lab/scenarios/01-crashloop-missing-env/alert_fixture.json
# resolve it:
WEBHOOK_URL=http://127.0.0.1:8000 WEBHOOK_TOKEN='<whsec_ token>' \
  ./scripts/send_fixture.sh incident-investigation-lab/scenarios/01-crashloop-missing-env/alert_fixture_resolved.json
```

Expect HTTP 202 with `{"received":1,"accepted":1,"skipped":0}`.
