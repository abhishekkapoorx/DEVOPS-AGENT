from datetime import datetime, timezone
from types import SimpleNamespace
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete

from agent_server.api.settings import create_settings_router
from agent_server.auth import issue_access_token
from agent_server.auth_sessions import AuthSessionService
from agent_server.persistence.postgres import AlertRow, InvestigationRow


class MemoryAuthRepository:
    pass


class FakeSecretRepository:
    def __init__(self):
        self.webhooks = []
        self.resources = []
        self.clusters = []

    async def create_webhook_secret(self, user_id, name):
        row = SimpleNamespace(id="webhook-1", user_id=user_id, name=name, created_at=datetime.now(timezone.utc), last_used_at=None)
        self.webhooks.append(row)
        return row, "whsec_once"

    async def list_webhook_secrets(self, user_id):
        return self.webhooks

    async def create_kubernetes_cluster(self, user_id, name, namespaces):
        cluster = SimpleNamespace(
            id="cluster-1", owner_user_id=user_id, display_name=name,
            namespaces=namespaces, last_seen_at=None, revoked_at=None,
        )
        self.clusters.append(cluster)
        return cluster, "k8sconn_test", "whsec_cluster"

    async def list_kubernetes_clusters(self, user_id):
        return [cluster for cluster in self.clusters if cluster.owner_user_id == user_id]

    async def get_kubernetes_cluster(self, user_id, cluster_id):
        return next((cluster for cluster in self.clusters if cluster.id == cluster_id and cluster.owner_user_id == user_id), None)

    async def decrypt_kubernetes_cluster_token(self, cluster):
        return "k8sconn_test"

    async def rotate_kubernetes_cluster(self, user_id, cluster_id):
        cluster = await self.get_kubernetes_cluster(user_id, cluster_id)
        return (cluster, "whsec_rotated") if cluster else None

    async def revoke_webhook_secret(self, user_id, secret_id):
        return True

    async def save_resource_secret(self, user_id, provider, name, value):
        row = SimpleNamespace(id="resource-1", provider=provider, name=name, updated_at=datetime.now(timezone.utc))
        self.resources.append(row)
        return row

    async def list_resource_secrets(self, user_id):
        return self.resources

    async def delete_resource_secret(self, user_id, secret_id):
        return True


def _client():
    auth = AuthSessionService(
        repository=MemoryAuthRepository(),
        approval_provider=object(),
        access_token_secret="test-secret",
    )
    app = FastAPI()
    store = FakeSecretRepository()
    app.include_router(
        create_settings_router(
            sessions=lambda: None,
            secret_repository=store,
            auth_service=auth,
            template_dir=__import__("pathlib").Path("agent_server/templates"),
        )
    )
    client = TestClient(app, cookies={"devops_access_token": issue_access_token("test-secret", "user-1")})
    return client, store


def test_settings_page_generates_one_time_webhook_secret():
    client, store = _client()

    response = client.post("/settings/webhook-secrets", data={"name": "kind-alertmanager"})

    assert response.status_code == 200
    assert "whsec_once" in response.text
    assert "credentials: whsec_once" in response.text
    assert 'href="/investigations"' in response.text
    assert "Workspace" in response.text
    assert response.text.count('aria-label="Primary navigation"') == 1
    assert store.webhooks[0].name == "kind-alertmanager"


def test_kubernetes_cluster_page_generates_owner_scoped_install_artifacts():
    client, store = _client()

    response = client.post(
        "/settings/clusters",
        data={"name": "production", "namespaces": "payments,checkout"},
    )

    assert response.status_code == 200
    assert "whsec_cluster" in response.text
    assert store.clusters[0].namespaces == ["checkout", "payments"]
    assert "github.com/abhishekkapoorx/DEVOPS-AGENT/releases/download/v0.1.0" in response.text
    raw = client.get("/settings/collector-manifests/cluster-1/raw")
    helm = client.get("/settings/collector-manifests/cluster-1/helm")
    kustomize = client.get("/settings/collector-manifests/cluster-1/kustomize")

    assert raw.status_code == helm.status_code == kustomize.status_code == 200
    assert "k8sconn_test" in raw.text
    assert helm.headers["content-type"] == "application/yaml"
    assert 'clusterId: "cluster-1"' in helm.text
    assert kustomize.headers["content-type"] == "application/zip"


def test_other_user_cannot_download_cluster_credentials():
    client, _ = _client()
    client.post("/settings/clusters", data={"name": "production", "namespaces": "payments"})
    client.cookies.set("devops_access_token", issue_access_token("test-secret", "user-2"))

    response = client.get("/settings/collector-manifests/cluster-1/raw")

    assert response.status_code == 404


def test_cluster_credential_rotation_invalidates_old_package_and_shows_new_webhook_token():
    client, _ = _client()
    client.post("/settings/clusters", data={"name": "production", "namespaces": "payments"})

    response = client.post("/settings/clusters/cluster-1/rotate")

    assert response.status_code == 200
    assert "whsec_rotated" in response.text
    assert "/settings/collector-manifests/cluster-1/raw" in response.text
    assert response.headers["cache-control"] == "no-store"


def test_settings_page_offers_all_alertmanager_installation_formats():
    client, _ = _client()

    response = client.post("/settings/webhook-secrets", data={"name": "kind-alertmanager"})

    assert response.status_code == 200
    assert "Download Kustomize bundle" in response.text
    assert "Download Helm values" in response.text
    assert "Download Operator manifest" in response.text
    artifact_id = response.text.split("/settings/webhook-manifests/", 1)[1].split("/", 1)[0]

    kustomize = client.get(f"/settings/webhook-manifests/{artifact_id}/kustomize")
    helm = client.get(f"/settings/webhook-manifests/{artifact_id}/helm")
    operator = client.get(f"/settings/webhook-manifests/{artifact_id}/operator")

    assert kustomize.status_code == 200
    assert kustomize.headers["content-type"] == "application/zip"
    assert b"webhook-secret.yaml" in kustomize.content
    assert helm.status_code == 200
    assert "credentials_file:" in helm.text
    assert operator.status_code == 200
    assert "kind: AlertmanagerConfig" in operator.text


def test_settings_json_endpoint_never_lists_raw_secret():
    client, _ = _client()
    client.post("/settings/webhook-secrets", data={"name": "kind-alertmanager"})

    response = client.get("/v1/settings/webhook-secrets")

    assert response.status_code == 200
    assert "secret" not in response.json()[0]


def test_settings_page_redirects_unauthenticated_users_to_login():
    auth = AuthSessionService(
        repository=MemoryAuthRepository(),
        approval_provider=object(),
        access_token_secret="test-secret",
    )
    app = FastAPI()
    app.include_router(
        create_settings_router(
            sessions=lambda: None,
            secret_repository=FakeSecretRepository(),
            auth_service=auth,
            template_dir=__import__("pathlib").Path("agent_server/templates"),
        )
    )

    response = TestClient(app).get("/settings", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


class FakeInvestigationSession:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []
        self.deleted = []
        self.commits = 0

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def scalars(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(all=lambda: self.rows)

    async def scalar(self, statement):
        self.statements.append(statement)
        compiled = statement.compile()
        owner = compiled.params.get("owner_user_id_1")
        investigation_id = compiled.params.get("id_1")
        return next(
            (
                row
                for row in self.rows
                if row.owner_user_id == owner and row.id == investigation_id
            ),
            None,
        )

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace()

    async def delete(self, row):
        self.deleted.append(row)

    async def commit(self):
        self.commits += 1


def _investigation_row(
    *,
    investigation_id="inv-1",
    owner_user_id="user-1",
    first_seen_at=datetime(2026, 3, 2, tzinfo=timezone.utc),
    status="completed",
):
    return SimpleNamespace(
        id=investigation_id,
        owner_user_id=owner_user_id,
        alertname="KubePodCrashLooping",
        status=status,
        namespace="default",
        workload="checkoutservice",
        severity="critical",
        occurrence_count=1,
        first_seen_at=first_seen_at,
        last_seen_at=first_seen_at,
        resolved_at=None,
        result={},
        verifier_report={},
    )


def _investigation_client(rows):
    auth = AuthSessionService(
        repository=MemoryAuthRepository(),
        approval_provider=object(),
        access_token_secret="test-secret",
    )
    session = FakeInvestigationSession(rows)
    app = FastAPI()
    app.include_router(
        create_settings_router(
            sessions=session,
            secret_repository=FakeSecretRepository(),
            auth_service=auth,
            template_dir=Path("agent_server/templates"),
        )
    )
    client = TestClient(
        app,
        cookies={"devops_access_token": issue_access_token("test-secret", "user-1")},
    )
    return client, session


def test_investigations_page_filters_dates_and_groups_by_week():
    rows = [
        _investigation_row(
            investigation_id="inv-march-2",
            first_seen_at=datetime(2026, 3, 2, tzinfo=timezone.utc),
        ),
        _investigation_row(
            investigation_id="inv-march-9",
            first_seen_at=datetime(2026, 3, 9, tzinfo=timezone.utc),
        ),
    ]
    client, session = _investigation_client(rows)

    response = client.get(
        "/investigations?start_date=2026-03-01&end_date=2026-03-10&group_by=week"
    )

    assert response.status_code == 200
    assert "2026-W10" in response.text
    assert "2026-W11" in response.text
    compiled = session.statements[0].compile()
    assert datetime(2026, 3, 1, tzinfo=timezone.utc) in compiled.params.values()
    assert datetime(2026, 3, 11, tzinfo=timezone.utc) in compiled.params.values()


def test_investigation_delete_is_owner_scoped_and_removes_linked_alerts():
    client, session = _investigation_client([_investigation_row()])

    response = client.post("/investigations/inv-1/delete", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/investigations"
    assert len(session.deleted) == 1
    assert session.deleted[0].id == "inv-1"
    assert session.commits == 1
    assert any(
        isinstance(statement, type(delete(AlertRow)))
        for statement in session.statements
    )
    select_statement = session.statements[0].compile()
    assert "user-1" in select_statement.params.values()


def test_investigation_delete_cannot_delete_another_users_report():
    client, session = _investigation_client(
        [_investigation_row(owner_user_id="user-2")]
    )

    response = client.delete("/v1/investigations/inv-1")

    assert response.status_code == 404
    assert session.deleted == []
    assert session.commits == 0


def test_running_investigation_cannot_be_deleted():
    client, session = _investigation_client([_investigation_row(status="running")])

    response = client.delete("/v1/investigations/inv-1")

    assert response.status_code == 409
    assert session.deleted == []
    assert session.commits == 0
