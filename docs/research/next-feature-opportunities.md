# Next Feature Opportunities for DevOps Agent

**Research date:** 2026-11-29
**Decision:** Prioritize incident-to-change correlation, with an authenticated CLI handoff as the first user-facing slice.

## Executive recommendation

The next feature should connect an existing incident investigation to the repository revision and deployment that may explain it. This makes the CLI and incident web app work as one workflow: an engineer receives an alert, opens an evidence-backed investigation, attaches or correlates the relevant change context, validates the likely cause, and records the response. Treat change correlation as a lead—not proof of causation—and retain the current read-only investigation boundary.

This is a product recommendation based on the repository's current interfaces and the official platform capabilities below; it is not a claim that a particular deployment provider is already supported.

## Current product baseline

- The [CLI/local Tool Service architecture](../specs/09-client-local-tool-service.md) supports local `git`, cloud, Docker, Kubernetes, and file tools. Commands require approval and run on the user's machine; the backend does not mount the workspace.
- The [investigation workflow](../../agent_server/docs/website/investigations.md) starts from Alertmanager alerts, deduplicates/group alerts, collects bounded Kubernetes evidence, verifies evidence-linked hypotheses, and presents reports in the web app and authenticated JSON API. Optional Slack briefing already exists.
- The current Kubernetes collectors include workload templates, ReplicaSet revisions, and image references, but the investigation data model and report do not show a source-control revision or deployment-system event. The CLI also has no investigation handoff today. This leaves a gap between the local repository context and the cluster evidence.
- Investigations are explicitly read-only in the [domain glossary](../../GLOSSARY.md) and [investigation documentation](../../agent_server/docs/website/investigations.md). Keep that behavior intact in the recommended MVP.

## Why this is the best next step

1. **It joins the two existing product surfaces.** The CLI knows the checked-out repository and can act in a user's local context; the incident app knows the alert, workload, and collected cluster evidence. Neither current flow joins those facts.
2. **The missing signal is actionable.** A revision/deployment timeline can help an on-call engineer test whether a recent rollout aligns with an alert, without claiming that temporal proximity proves root cause.
3. **It builds on integration points instead of replacing them.** Alertmanager already groups related alerts into notifications ([Prometheus Alertmanager concepts](https://prometheus.io/docs/alerting/latest/alertmanager/)). Deployment systems can provide revision and rollout events: GitHub deployments record a ref/SHA and deployment statuses, while Argo CD can send webhook notifications containing sync revision and changed resources/images ([GitHub deployment API](https://docs.github.com/en/rest/deployments/deployments), [Argo CD notification examples](https://argo-cd.readthedocs.io/en/stable/operator-manual/notifications/examples/)).
4. **It avoids rebuilding observability.** Kubernetes supports querying/watch events, but Kubernetes does not provide native cluster-level log storage; its logging guidance describes separate backends for durable log storage and querying ([kubectl events](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_events/), [Kubernetes logging architecture](https://kubernetes.io/docs/concepts/cluster-administration/logging/)). The product should show evidence source and freshness, not imply complete historical coverage.
5. **It advances incident learning.** Google's incident-management guidance emphasizes documenting work, communicating during response, and learning from incidents ([Google SRE Incident Management Guide](https://sre.google/resources/practices-and-processes/incident-management-guide/)). Correlation is a practical foundation for a later response timeline and follow-up workflow.

## Proposed roadmap

### 1. MVP — Incident-to-change context

**CLI handoff:** Add a proposed command such as `devops-agent incident attach <id>`. Reuse existing CLI authentication. Before submission, show a preview and require the user to confirm. Start with repository identifier, branch, commit SHA, dirty/clean state, and selected cluster/namespace/workload context when available. Do not transmit diffs, credentials, kubeconfig, or environment values.

**Deployment events:** Add one deployment-event adapter and a normalized event record with repository, revision, environment, status, time, workload/resource identifiers, image references, and source/provider. Select the first provider from customer discovery; do not implement GitHub and Argo CD simultaneously. GitHub's API can expose deployment refs/SHAs and statuses, while Argo CD's webhook example includes a sync revision and changed resources/images. Argo CD explicitly notes its changed-resources example is not valid for Server-Side Apply, so the report must preserve source-specific limitations.

**Investigation UI/report:** Add an owner-checked, authenticated way to attach context and show a timestamped change timeline beside existing evidence. Match on the strongest available identifiers (revision, workload, namespace, environment, image) and present an explicit confidence/provenance label. Say “recent change associated with this workload,” not “root cause,” unless evidence supports the claim. Preserve report ownership checks, redaction, audit logging, input/output bounds, and degraded-investigation behavior documented in the [investigation guide](../../agent_server/docs/website/investigations.md).

**Pilot success measures:** Compare a small on-call pilot against a pre-feature baseline: time to first useful change context, fraction of eligible incidents with a revision/deployment match, responder usefulness rating, and incorrect-correlation rate. Do not optimize only for the number of events ingested.

### 2. Follow-up — Response and learning workspace

Extend the report into a durable incident timeline: responder notes, validated read-only checks, links to runbooks, communication updates, and explicit follow-up items with owners/status. Let responders export/share a concise incident brief through the existing integration surface, without silently exposing raw logs or sensitive evidence. Use resolved alerts plus responder-entered outcomes to distinguish what was observed, what was tried, and what remains unknown. Add task-system integrations only after the first pilot identifies where teams actually track corrective work.

### 3. Later — Governed remediation

Only after the read-only workflow is proven, consider one narrowly scoped, user-approved remediation action. Keep it separate from investigation: show the exact proposed change, require explicit per-action approval, support dry-run where available, enforce idempotency and a strict allowlist, and record actor, inputs, result, and rollback guidance. Kubernetes recommends least privilege and namespace-level permissions where possible; avoid wildcard access and broad credentials ([Kubernetes RBAC good practices](https://kubernetes.io/docs/concepts/security/rbac-good-practices/)). Do not make autonomous cluster writes part of the MVP.

## Product and implementation guardrails

- Keep the current incident report useful when a source/deployment integration is absent or unavailable; label missing or stale context rather than fabricating an association.
- Treat commit, image, log, alert, and deployment metadata as sensitive operational data. Minimize what is sent and retained; show its origin and collection time.
- Preserve the local-execution boundary: the CLI should explicitly transmit only the context the user approved, not grant the backend ambient access to the user's repository.
- Maintain the read-only Investigation definition. Any future write capability needs a separate design/security decision and explicit user-controlled authorization.
- Avoid building a general log store or full metrics platform as the next feature. Integrate references to customer-owned observability systems later if pilot feedback shows the existing bounded evidence is insufficient.

## Primary sources

### Repository sources

- [Client and local Tool Service architecture](../specs/09-client-local-tool-service.md)
- [Investigation Agent guide and evidence boundaries](../../agent_server/docs/website/investigations.md)
- [Domain glossary](../../GLOSSARY.md)

### Official platform and practice sources

- [Prometheus Alertmanager concepts](https://prometheus.io/docs/alerting/latest/alertmanager/)
- [GitHub REST API: deployments](https://docs.github.com/en/rest/deployments/deployments)
- [Argo CD notifications: deployment examples](https://argo-cd.readthedocs.io/en/stable/operator-manual/notifications/examples/)
- [Kubernetes `kubectl events` reference](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_events/)
- [Kubernetes logging architecture](https://kubernetes.io/docs/concepts/cluster-administration/logging/)
- [Kubernetes RBAC good practices](https://kubernetes.io/docs/concepts/security/rbac-good-practices/)
- [Google SRE Incident Management Guide](https://sre.google/resources/practices-and-processes/incident-management-guide/)
