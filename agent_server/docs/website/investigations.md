# Investigation Agent

The Investigation Agent turns Alertmanager firing and resolved alerts into
durable, evidence-backed reports. It collects a bounded set of read-only
Kubernetes evidence, optionally asks a configured language model to form
hypotheses, verifies that each claim is grounded in collected evidence, and
stores the report for review. It does not change cluster resources.

Start with [Connect a Kubernetes cluster](/docs/investigations/kubernetes-collector)
to install the tenant-scoped, read-only collector and configure the
cluster-specific Alertmanager credential. A signed-in user can review reports
under **Investigations**.

## Processing lifecycle

1. **Receive and authenticate.** Alertmanager sends a webhook to
   `/webhook/alertmanager` with the generated bearer token. The request is
   normalized per alert so a malformed item does not discard other valid
   alerts in the same group.
2. **Persist and deduplicate.** The server stores the alert, associates it with
   an investigation, and records audit events. Repeated delivery of the same
   delivery is idempotent; active alerts with the same fingerprint are
   grouped into one investigation with an occurrence count.
3. **Collect deterministic evidence.** The server creates a durable job for
   the cluster bound to the authenticated Alertmanager credential. That
   cluster's outbound collector reads pod status, recent events, current and
   previous logs, workload rollout details, service endpoints, and namespace
   health using its namespace-scoped ServiceAccount. The hosted worker has no
   Kubernetes credentials. Missing alert labels can make some collectors no-op.
4. **Analyze and verify.** If a model is configured, the agent proposes
   hypotheses and checks claim citations against the collected evidence.
   Unverifiable claims are dropped. If model analysis is unavailable or
   fails, the deterministic context pack is still retained and the report is
   marked degraded.
5. **Persist and present.** The report, evidence summaries, run metrics, and
   audit events are saved. The web interface and JSON API expose only data
   belonging to the authenticated user.

## Evidence and limits

The current collector set is intentionally read-only and bounded:

| Collector | Evidence collected |
| --- | --- |
| `kubernetes.pod_status` | Pod phase, conditions, container states, restart count, and resources. |
| `kubernetes.events` | Up to the 20 most recent matching pod or namespace events. |
| `kubernetes.logs` | Current and previous logs, limited to the latest 200 lines each. |
| `kubernetes.rollout_history` | Deployment template, ReplicaSet revisions, images, environment variable names, resources, and probes. |
| `kubernetes.endpoints` | Service selector and ready/not-ready endpoint counts. |
| `kubernetes.namespace_overview` | Namespace pod totals and non-ready pod summaries. |

The collector API enforces an allowlist, job expiry and claim leases, schema
validation, a maximum request and result size, and tenant/cluster/namespace
matching. Evidence is redacted before persistence. Logs, raw alert payloads,
and evidence can contain sensitive operational data; keep access to the
service and database limited.

## Report contents and access

A report includes the alert identity and status, occurrence and time metadata,
evidence summaries, and (when available) ranked hypotheses with a readable
explanation, evidence-backed claims, short source excerpts, conditional
possible solutions, and verification metrics. A claim's excerpt is retained
only when it exactly matches its cited evidence and contains the claim's
concrete details; older reports without excerpts remain readable through their
evidence references. Possible solutions are recommendations for responders to
evaluate, not actions taken by the agent. A degraded report includes a reason
and the deterministic context rather than fabricated analysis.

- Browser: sign in and open **Investigations**.
- JSON list: `GET /v1/investigations`.
- JSON detail: `GET /v1/investigations/{investigation_id}`.

The JSON endpoints require a valid user session. Requests for another user's
investigation return not found. The service currently exposes the report JSON;
it does not provide a separate downloadable report file.

## Developer guide

The implementation is split by responsibility:

- `agent_server/alertmanager.py` validates and normalizes Alertmanager data.
- `agent_server/ingest/service.py` stores alerts, handles deduplication, and
  creates or updates investigations.
- `agent_server/investigations/worker.py` claims queued investigations and
  records completion or retry state.
- `agent_server/api/collector.py` authenticates connector calls, claims jobs,
  validates results, redacts evidence, and records audit events.
- `agent_collector/` implements the in-cluster, read-only Kubernetes collector.
- `agent_server/collector_manifests.py` generates the raw YAML, Helm values,
  and Kustomize ZIP installation packages.
- `agent_server/investigations/runner.py` coordinates collection, analysis,
  persistence, and the optional Slack briefing.
- `agent_server/api/settings.py` serves the authenticated investigation pages
  and JSON API.

Useful focused tests include `tests/test_alertmanager_webhook.py`,
`tests/test_investigation_runner.py`, and `tests/test_settings_pages.py`. When
changing evidence behavior, preserve read-only access, redaction, ownership
checks, degraded-run handling, and audit coverage.

## Troubleshooting

- **No investigation appears:** confirm Alertmanager can reach the public
  webhook URL and that the bearer token is current. Check webhook delivery and
  worker logs.
- **Report is degraded:** inspect the recorded reason. Model configuration is
  optional; Kubernetes evidence can still be collected without model analysis.
- **Evidence is missing:** check that the alert used the cluster-specific
  webhook token, the namespace is allowlisted, the collector is connected, and
  its generated Role/RoleBinding is installed. See the
  [collector guide](/docs/investigations/kubernetes-collector).
- **Manifest downloads fail:** confirm the cluster is active and you are signed
  in as its owner. Personalized packages contain credentials and are served
  with no-store caching.
