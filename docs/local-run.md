# Local end-to-end run

From the repository root in PowerShell:

```powershell
.\scripts\dev.ps1 setup
.\scripts\dev.ps1 start
.\.venv\Scripts\devops-agent.exe --api-url http://127.0.0.1:8000
```

`setup` creates `.env` only when missing, fills only missing or placeholder
local auth/encryption secrets, creates `.venv`, and installs the CLI and source
collector. Set a model provider and key in `.env` for full LLM analysis. `start`
builds and starts Postgres, migrations, API, and worker, then waits for the API
readiness check.
Stop with `.\scripts\dev.ps1 stop` (Compose retains the Postgres volume).

The launcher is optional. To run the steps manually, copy `.env.example` to
`.env`, configure the required provider values, then start Compose and install
the CLI as described in [the root README](../README.md).

The CLI starts the local helper in the current directory. The helper receives tool requests over SSE, asks for approval before shell commands and file changes, executes locally, and returns results to the backend. No workspace mount is configured in Compose.

Select a model provider in `.env` and provide its key. `DEVOPS_AGENT_ENABLE_MCP_AGENTS` must remain false; enabling it exits with an unsupported-feature message.

## Test the collector source locally

For a local kind demo before publishing a collector image, register the cluster
in **Settings → Secrets and webhooks** and download its private Helm values
file. Run the repository source against the host kubeconfig:

```powershell
python -m agent_collector.local_runner `
  --values "$HOME\Downloads\devops-agent-collector-kind-demo-cluster-values.yaml" `
  --kubeconfig "$HOME\.kube\config"
```

This development-only runner uses the host kubeconfig's permissions instead
of the collector ServiceAccount. Use it only with a disposable local cluster;
the production collector still loads its in-cluster ServiceAccount.
