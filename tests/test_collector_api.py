from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_server.api.collector import create_collector_router


class FakeSecretRepository:
    def __init__(self):
        self.clusters = {
            "collector-a": SimpleNamespace(
                id="cluster-a", owner_user_id="tenant-a", namespaces=["payments"]
            ),
            "collector-b": SimpleNamespace(
                id="cluster-b", owner_user_id="tenant-b", namespaces=["payments"]
            ),
        }

    async def authenticate_kubernetes_connector(self, token):
        return self.clusters.get(token)


class FakeSession:
    def __init__(self, job=None, cluster_id=None):
        self.job = job
        self.cluster_id = cluster_id
        self.added = []
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def scalar(self, statement):
        if self.cluster_id and self.job and self.job.cluster_id != self.cluster_id:
            return None
        return self.job

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        self.commits += 1


def _client(session):
    app = FastAPI()
    app.include_router(
        create_collector_router(
            sessions=lambda: session,
            secret_repository=FakeSecretRepository(),
        )
    )
    return TestClient(app)


def test_collector_receives_only_jobs_for_its_authenticated_cluster():
    now = datetime.now(timezone.utc)
    job = SimpleNamespace(
        id="job-1", cluster_id="cluster-a", owner_user_id="tenant-a",
        investigation_id="investigation-a", namespace="payments",
        workload="checkout", pod="checkout-123", container="app", service="checkout",
        status="pending", expires_at=now + timedelta(minutes=1), created_at=now,
        claimed_at=None, error=None,
    )
    session = FakeSession(job, cluster_id="cluster-a")

    response = _client(session).get(
        "/v1/collector/jobs/next", headers={"Authorization": "Bearer collector-a"}
    )

    assert response.status_code == 200
    assert response.json()["job"]["cluster_id"] == "cluster-a"
    assert response.json()["job"]["namespace"] == "payments"
    assert job.status == "claimed"


def test_collector_cannot_submit_evidence_for_another_tenant_job():
    now = datetime.now(timezone.utc)
    foreign_job = SimpleNamespace(
        id="job-tenant-b", cluster_id="cluster-b", owner_user_id="tenant-b",
        investigation_id="investigation-b", namespace="payments", status="claimed",
        expires_at=now + timedelta(minutes=1),
    )
    client = _client(FakeSession(foreign_job, cluster_id="cluster-a"))

    response = client.post(
        "/v1/collector/jobs/job-tenant-b/result",
        headers={"Authorization": "Bearer collector-a"},
        json={"evidence": []},
    )

    assert response.status_code == 404
    assert foreign_job.status == "claimed"


def test_collector_rejects_missing_or_revoked_authentication():
    client = _client(FakeSession())

    missing = client.get("/v1/collector/jobs/next")
    revoked = client.get(
        "/v1/collector/jobs/next", headers={"Authorization": "Bearer unknown"}
    )

    assert missing.status_code == 401
    assert revoked.status_code == 401
