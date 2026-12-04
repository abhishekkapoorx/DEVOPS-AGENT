# Demo command sequence (Online Boutique → investigation)

For the shortest path, run these commands from the repository root in
PowerShell:

```powershell
.\scripts\dev.ps1 setup       # once: local secrets, venv, CLI and collector dependencies
.\scripts\dev.ps1 demo-start # backend, kind/Boutique, monitoring, collector and forwards
```

On first full-demo startup, sign in, register the cluster, download its private
collector values file, and enter the cluster-specific webhook token when
prompted. The launcher saves that token to ignored `.env.monitoring`, separate
from the API `.env`. Use `.\scripts\dev.ps1 monitoring-refresh` after rotating
cluster credentials. The launcher opens separate terminals for the collector
and port-forwards; keep them running. See [the recording guide](operations/demo-recording.md)
for the shot order and narration.

For safety, the full-demo launcher switches the current kubectl context to
`kind-demo-cluster`; the local collector uses the host kubeconfig permissions.

To run only the backend and CLI, use `.\scripts\dev.ps1 start`; then run
`.\.venv\Scripts\devops-agent.exe --api-url http://127.0.0.1:8000`.

The manual multi-terminal setup below is retained as a troubleshooting
reference. You do not need it when using the launcher.

## Manual setup reference

## Terminal legend

| Terminal | Shell | Purpose |
|---|---|---|
| **A** | PowerShell | kind cluster, boutique, kubectl |
| **B** | PowerShell | backend API + worker (Docker Compose) |
| **C** | Git Bash | monitoring scripts, scenario runner |
| **D** | PowerShell | local source collector (host kubeconfig; no GHCR image pull) |
| **E** | PowerShell | DevOps Agent CLI/TUI and local tool approvals |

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

Put that value in `DEVOPS_AGENT_ACCESS_TOKEN_SECRET`. Also set a provider key and `ENCRYPTION_KEY` (base64 of 32 bytes: `openssl rand -base64 32`). The Alertmanager cluster token belongs in `.env.monitoring`, never in the API `.env`.

```powershell
docker compose --env-file .env up --build -d
docker compose --env-file .env ps
```

---

## Phase 2 — pre-record: cluster registration (browser, :8000)

1. Open `http://127.0.0.1:8000`, sign up / sign in.
2. **Settings → Secrets & webhooks** → register cluster `kind-demo-cluster` with allowed namespace `default`.
3. Copy the cluster-specific `whsec_...` Alertmanager token when shown. Note the endpoint `http://127.0.0.1:8000/webhook/alertmanager`.
4. Download the generated Helm values file. It contains a separate collector credential; treat it as a secret. Do not commit it.
5. Optional: **Settings → Integrations → Slack** → add `https://hooks.slack.com/services/...`.

The cluster-specific `whsec_...` token is for Alertmanager only. The API accepts database-backed webhook secrets and has no global token or `system` fallback.

---

## Phase 3 — pre-record: monitoring stack (Terminal C, Git Bash)

```bash
cd /d/Projects/DEVOPS-AGENT
read -rsp 'Cluster Alertmanager token: ' ALERTMANAGER_CLUSTER_TOKEN; export ALERTMANAGER_CLUSTER_TOKEN; echo
make monitoring-up
unset ALERTMANAGER_CLUSTER_TOKEN
```

Enter the cluster-specific Alertmanager token copied in Phase 2. It is used to
create the monitoring Secret and is not passed to the API. The launcher stores
it in ignored `.env.monitoring`; manual installs can copy
`.env.monitoring.example` and fill `ALERTMANAGER_CLUSTER_TOKEN`.

This installs pinned `kube-prometheus-stack 68.4.0` (Grafana enabled), creates the required operator TLS Secret, and applies `prometheus-rules.yaml`, the Grafana dashboard, and a legacy read-only RBAC sample. The local source collector uses the host kubeconfig; it does not use that sample ServiceAccount.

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

## Phase 4 — pre-record: local collector + baseline

The demo runs the collector **from repository source on the host**. It does
not require a published GHCR image, a kubeconfig mounted into the backend, or
`compose.demo.yaml`. Verify the host kubeconfig points at the intended local
cluster and is reachable from PowerShell:

```powershell
cd D:\Projects\DEVOPS-AGENT
kubectl config current-context       # expect kind-demo-cluster
kubectl get nodes
```

Terminal D (PowerShell), run the collector with the private values downloaded
in Phase 2 and the regular host kubeconfig:

```powershell
cd D:\Projects\DEVOPS-AGENT
.\.venv\Scripts\python.exe -m pip install -r requirements-collector.txt
.\.venv\Scripts\python.exe -m agent_collector.local_runner `
  --values "$HOME\Downloads\devops-agent-collector-kind-demo-cluster-values.yaml" `
  --kubeconfig "$HOME\.kube\config"
```

Keep Terminal D running during the investigation. Its status in Settings should
change from **collector not connected** to a recent **last seen** time. This
development-only runner uses the host kubeconfig's permissions; use only the
disposable demo cluster. Production installs use the in-cluster ServiceAccount
and generated namespace-scoped RBAC instead.

Baseline snapshot (Terminal C):

```bash
cd /d/Projects/DEVOPS-AGENT
export NAMESPACE=default
make scenario-snapshot
make scenario-status               # expect: No active scenarios
```

---

## LIVE: recording order

### 1. Healthy state (Terminal A)
```powershell
kubectl -n default get pods
```

### 2. Real app (browser :8081)
Open `http://localhost:8081`.

### 3. Inject the failure (Terminal C)
```powershell
.\scripts\dev.ps1 inject -Scenario 01-crashloop-missing-env
```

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
docker compose --env-file .env logs -f api worker
```

### 7. Show the report (browser :8000)
`http://127.0.0.1:8000/investigations` → open the newest investigation.

### 8. Slack (if configured)
Show the briefing in the channel.

### 9. Optional raw signals (Terminal A)
```powershell
kubectl -n default get events --sort-by=.lastTimestamp | Select-Object -Last 20
```

### 10. Revert (Terminal C)
```powershell
.\scripts\dev.ps1 revert -Scenario 01-crashloop-missing-env
.\scripts\dev.ps1 scenario-status
```

### 11. Resolution (browser :9093)
Alertmanager shows `KubePodCrashLooping` as resolved.

### 12. Restore confirmation (Terminal A)
```powershell
kubectl -n default rollout status deployment/checkoutservice --timeout=120s
kubectl -n default get pods -l app=checkoutservice
```
Expect the deployment rolled out and Ready before ending the demo.

---

## CLI demo: local Kubernetes + repository context

The CLI is a companion demo: it uses the user's locally installed tools and
current kubeconfig. It does not open or query the saved investigation report;
use the report page above for the evidence-backed investigation.

From Terminal E (PowerShell), sign in once and start the TUI:

```powershell
.\.venv\Scripts\devops-agent.exe --auth --api-url http://127.0.0.1:8000
.\.venv\Scripts\devops-agent.exe --api-url http://127.0.0.1:8000 --tui
```

Run these prompts in the TUI. Approve each requested local command after
reviewing it; keep the cluster context on `kind-demo-cluster`.

1. **Show local context safely:**
   > Using kubectl only, confirm the current context and summarize pod readiness and restart counts in namespace default. Read-only; do not change resources.

   Expected: the CLI invokes the user's local `kubectl`; before injection,
   checkoutservice pods should be ready.

2. **Explain the demo change without running it:**
   > Inspect the scenario 01-crashloop-missing-env scripts. Tell me the exact environment variable they remove and the command/script that restores the baseline. Do not execute either script.

   Expected: `PRODUCT_CATALOG_SERVICE_ADDR`, plus the scenario's `revert.sh`;
   no cluster mutation is requested.

3. **Re-inject the reversible fault for the CLI segment:**

   ```powershell
   .\scripts\dev.ps1 inject -Scenario 01-crashloop-missing-env
   ```

   Wait for the scenario runner to report `CrashLoopBackOff` before running
   prompt 4.

4. **Inspect the fault while it is active:**
   > Using read-only kubectl commands, inspect the unready checkoutservice pod, its recent events, and its previous logs. Identify the concrete startup failure and cite the command output. Do not apply a fix.

   Expected: the pod shows `CrashLoopBackOff` and the log mentions missing
   `PRODUCT_CATALOG_SERVICE_ADDR`. Do not display Secrets or kubeconfig data.

5. **Restore (Terminal C), then verify from the CLI:**

   ```powershell
   .\scripts\dev.ps1 revert -Scenario 01-crashloop-missing-env
   .\scripts\dev.ps1 scenario-status
   ```

   Then ask:

   > Recheck checkoutservice pod readiness and restart counts in namespace default. Read-only; do not change anything.

   Expected: the restored deployment is healthy. The CLI demonstrates local
   tool execution and approval; the browser report remains the source of the
   persisted evidence and verified investigation claims.

This second injection is intentional: the primary live recording already restored the
incident demo. The CLI segment has its own inject → inspect → revert sequence.
It showcases local tool execution and approvals without letting the agent
change cluster resources.

---

## Verification (speaker notes)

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

## Cleanup

```powershell
.\scripts\dev.ps1 demo-stop
```

The launcher prompts you to stop its collector and port-forward terminals,
reverts active scenarios, and stops Compose. It retains the kind cluster,
monitoring release (including its cluster Secret), and Postgres volume so the
next `demo-start` can reuse them without asking for the webhook token again.

---

## Fallback — fire a fixture instead of a live alert

Only if live Alertmanager delivery is too slow/flaky. The checked-in fixtures target the demo's `default` namespace and use representative pod names; collectors resolve a replacement pod by workload if that name is stale.

```bash
cd /d/Projects/DEVOPS-AGENT
WEBHOOK_URL=http://127.0.0.1:8000 ALERTMANAGER_CLUSTER_TOKEN='<whsec_ token>' \
  ./scripts/send_fixture.sh incident-investigation-lab/scenarios/01-crashloop-missing-env/alert_fixture.json
# resolve it:
WEBHOOK_URL=http://127.0.0.1:8000 ALERTMANAGER_CLUSTER_TOKEN='<whsec_ token>' \
  ./scripts/send_fixture.sh incident-investigation-lab/scenarios/01-crashloop-missing-env/alert_fixture_resolved.json
```

Expect HTTP 202 with `{"received":1,"accepted":1,"skipped":0}`.
