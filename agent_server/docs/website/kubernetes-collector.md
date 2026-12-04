# Connect a Kubernetes cluster

The cluster collector reads a bounded set of Kubernetes evidence for alerts
associated with this cluster. It runs inside your cluster and initiates
outbound HTTPS requests to DevOps Agent. The hosted investigation worker never
receives Kubernetes API credentials.

## Set up

1. Sign in and open **Settings → Secrets and webhooks**.
2. Register a cluster and enter the namespaces the collector may read. Use a
   descriptive name. The cluster-specific Alertmanager endpoint and bearer
   token are shown once; store the token in your Alertmanager configuration.
3. Download the generated Helm values file. It contains the cluster endpoint,
   namespace allowlist, and collector credential; do not commit or share it.
4. Install the versioned chart archive directly from the GitHub Release:

   ```powershell
   helm upgrade --install devops-agent-collector `
     https://github.com/abhishekkapoorx/DEVOPS-AGENT/releases/download/v0.1.0/devops-agent-collector-0.1.0.tgz `
     --namespace devops-agent-system --create-namespace `
     --values .\devops-agent-collector-production-east-values.yaml
   ```

   This pulls the chart from GitHub and its version-matched image from GHCR.
   The same chart is also published at
   `oci://ghcr.io/abhishekkapoorx/charts/devops-agent-collector`.
   The collector polls the service over HTTPS; no inbound connection to your
   cluster is required.
5. Configure Alertmanager to send firing and resolved alerts to the displayed
   endpoint with the displayed bearer token. Use the existing
   [Alertmanager guide](./alertmanager.md) for receiver configuration.

## Other install packages

If you do not use Helm, Settings also creates a personalized one-file YAML or
Kustomize ZIP package. Each includes the deployment, authentication Secret,
and namespace-scoped read-only Roles and RoleBindings. Keep these packages
private. Their image reference is pinned to the server's configured collector
release.

## Raw YAML

Download the one-file YAML package and apply it:

```powershell
kubectl apply -f .\devops-agent-collector-production-east.yaml
```

## Helm values

The Helm values file is personalized and contains the cluster ID, allowed
namespaces, API URL, and collector credential. Use it with the versioned
GitHub release chart or the OCI chart URL above. Keep the file secret.

## Kustomize

Extract the generated ZIP file and apply its directory:

```powershell
Expand-Archive .\devops-agent-collector-production-east-kustomize.zip .\collector
kubectl apply -k .\collector
```

## Access and security

- Access is limited to the namespaces selected during cluster registration.
- The generated Roles permit `get`/`list` on pods, events, services,
  endpoints, deployments, and ReplicaSets, plus `get` on `pods/log`.
- The collector cannot write cluster resources, execute in containers, or read
  Kubernetes Secrets. Environment variable names may be included in evidence;
  values are not collected.
- Evidence is schema-validated, redacted, size-bounded, and stored with the
  authenticated cluster identity. Reports remain scoped to the account that
  owns the cluster.
- Revoke a cluster in Settings to invalidate its collector and Alertmanager
  credentials. Reinstall with a newly generated package after revocation.

## Troubleshooting

- **Collector not connected:** check the collector Deployment and logs, DNS,
  outbound HTTPS access to the configured service URL, and the cluster's
  last-seen time in Settings.
- **No evidence:** verify the alert used the cluster-specific webhook token,
  its namespace is on the allowlist, and the collector has the generated Role
  and RoleBinding in that namespace.
- **Forbidden API calls:** do not broaden access manually. Check that the
  installed package matches the registered namespaces and reinstall the
  current generated package.
- **Credential rotation:** use **Rotate credentials** in Settings and
  immediately deploy a newly generated package. Rotation invalidates the old
  collector and Alertmanager credentials; update the Alertmanager receiver
  with the newly displayed bearer token.

The raw YAML, Kustomize ZIP, and Helm values file contain a bearer credential
in a Kubernetes Secret or chart values. Restrict access to these downloads and
use Kubernetes Secret encryption at rest according to your cluster's security
policy.
