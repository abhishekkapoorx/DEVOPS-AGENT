# Production operations

## Deployment boundaries

- Deploy one backend with Postgres. Users install the CLI/helper package separately; the backend never mounts a user workspace.
- Run Alembic migrations as a release step and configure the public HTTPS URL, auth settings, token secret, model provider, and provider credentials on the server.
- Keep access and refresh tokens out of process arguments and logs. The CLI stores refresh credentials in the OS credential store when available.
- Tool requests are queued in the running API process and delivered over authenticated SSE. Run one API process until the request queue is moved to shared durable storage.
- Only one local helper can connect for an account at a time so the backend cannot route work to the wrong workspace.

## Release checks

1. Back up the database and apply migrations.
2. Check `/health/ready`, sign in a canary user, start a conversation, and complete a locally executed tool request.
3. Verify `DEVOPS_AGENT_ENABLE_MCP_AGENTS` is false. If true, startup must fail clearly.
4. Confirm the server starts without MCP dependencies and does not import indexing/RAG modules.
5. For a collector release, push a `vMAJOR.MINOR.PATCH` tag. The collector
   release workflow builds the multi-architecture image, packages and pushes
   the versioned Helm chart to GHCR, and creates/updates a GitHub Release with
   the chart archive.
6. Set `DEVOPS_AGENT_COLLECTOR_CHART_VERSION` on the API to the published
   chart version before generating customer values. Optionally set
   `DEVOPS_AGENT_COLLECTOR_IMAGE` to an explicit image reference; otherwise the
   generated raw/Kustomize manifests use the matching versioned GHCR image.
7. Make the collector image and chart packages public in GitHub Packages if
   customer clusters should pull them without registry credentials. Verify
   the tagged chart install and image pull in a test cluster before enabling
   customer onboarding.

## Security and retention

- Local shell commands always require user approval. File writes and deletes require approval; local paths must stay inside the helper's launch directory.
- Keep HTTPS at the public ingress. Do not log authorization headers, raw credentials, or unredacted tool results.
- Define retention for conversations and run events before production use. Monitor run queue age, helper timeouts, API errors, and database health.
- The in-process tool request queue is not shared across multiple API workers; use a single API worker in this release.
