import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_core.runtime import AgentResponse
from agent_server.alertmanager import NormalizedAlert
from agent_server.api.app import create_app
from agent_server.api.webhook import create_webhook_router
from agent_server.auth_sessions import AuthSessionService
from agent_server.persistence.memory import InMemoryConversationRepository


SCENARIO_FIXTURES = sorted(
    Path("incident-investigation-lab/scenarios").glob("*/alert_fixture*.json")
)


class FakeRuntime:
    async def run(self, request):
        return AgentResponse(message="unused")


class FakeSession:
    def __init__(self):
        self.rows = []
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def add(self, row):
        self.rows.append(row)

    async def commit(self):
        self.commits += 1


def _client(*, ingest=None, secret_store=True):
    session = FakeSession()

    def sessions():
        return session

    async def resolve_identity(token):
        if token == "valid":
            return "tenant-a", "cluster-a"
        if token == "generic":
            return "tenant-a"
        if token == "system":
            return "system"
        return None

    secret_repository = (
        SimpleNamespace(find_webhook_identity=resolve_identity)
        if secret_store
        else None
    )

    app = create_app(
        runtime=FakeRuntime(),
        conversations=InMemoryConversationRepository(),
        runs=InMemoryConversationRepository(),
        auth_service=AuthSessionService(
            repository=object(), approval_provider=object(), access_token_secret="test-secret"
        ),
        database_sessions=sessions,
        webhook_ingest_alerts=ingest,
        secret_repository=secret_repository,
    )
    client = TestClient(app)
    client.app.state.webhook_test_session = session
    return client, session


def _authorized_post(client, payload, token="valid"):
    return client.post(
        "/webhook/alertmanager",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.parametrize("fixture_path", SCENARIO_FIXTURES)
def test_alertmanager_fixture_is_accepted(fixture_path):
    client, session = _client()

    response = _authorized_post(client, json.loads(fixture_path.read_text()))

    assert response.status_code == 202
    assert response.json() == {"received": 1, "accepted": 1, "skipped": 0}
    assert session.commits == 1
    assert len(session.rows) == 1
    assert session.rows[0].body["version"] == "4"


def test_malformed_alert_is_skipped_without_discarding_valid_alert():
    client, _ = _client()
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())
    payload["alerts"].append({"status": "firing", "labels": {}})

    response = _authorized_post(client, payload)

    assert response.status_code == 202
    assert response.json() == {"received": 2, "accepted": 1, "skipped": 1}


def test_non_object_alert_is_skipped_without_invalidating_payload():
    client, _ = _client()
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())
    payload["alerts"].append("not-an-alert-object")

    response = _authorized_post(client, payload)

    assert response.status_code == 202
    assert response.json() == {"received": 2, "accepted": 1, "skipped": 1}


def test_wrong_version_is_rejected():
    client, session = _client()
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())
    payload["version"] = "3"

    response = _authorized_post(client, payload)

    assert response.status_code == 422
    assert "expected 4" in response.json()["detail"]
    assert session.rows == []


def test_oversized_body_is_rejected():
    client, _ = _client()
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())
    payload["commonAnnotations"]["description"] = "x" * (1024 * 1024)

    response = _authorized_post(client, payload)

    assert response.status_code == 413


@pytest.mark.parametrize("authorization", [None, "Bearer wrong"])
def test_invalid_or_missing_database_credentials_are_rejected(authorization):
    client, _ = _client()
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())
    headers = {} if authorization is None else {"Authorization": authorization}

    response = client.post("/webhook/alertmanager", json=payload, headers=headers)

    assert response.status_code == 401


def test_cluster_webhook_identity_is_attached_to_the_alert_and_raw_delivery():
    session = FakeSession()
    ingested = []

    async def resolve_identity(_token):
        return "tenant-a", "cluster-a"

    async def ingest(_session, alerts):
        ingested.extend(alerts)
        return []

    app = FastAPI()
    app.include_router(
        create_webhook_router(
            session_factory=lambda: session,
            ingest_alerts_fn=ingest,
            webhook_secret_owner=resolve_identity,
        )
    )
    payload = {
        "version": "4",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": "PodNotReady", "namespace": "payments"},
            "annotations": {"summary": "pod is not ready"},
            "startsAt": "2026-01-01T00:00:00Z",
            "endsAt": "0001-01-01T00:00:00Z",
        }],
    }

    response = TestClient(app).post(
        "/webhook/alertmanager",
        json=payload,
        headers={"Authorization": "Bearer cluster-webhook-token"},
    )

    assert response.status_code == 202
    assert session.rows[0].owner_user_id == "tenant-a"
    assert session.rows[0].cluster_id == "cluster-a"
    assert ingested[0].owner_user_id == "tenant-a"
    assert ingested[0].cluster_id == "cluster-a"


def test_environment_webhook_token_cannot_create_system_identity(monkeypatch):
    monkeypatch.setenv("WEBHOOK_TOKEN", "valid")
    client, session = _client()
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())

    response = _authorized_post(client, payload)

    assert response.status_code == 202
    assert session.rows[0].owner_user_id == "tenant-a"
    assert session.rows[0].cluster_id == "cluster-a"


def test_missing_secret_repository_fails_closed(monkeypatch):
    monkeypatch.setenv("WEBHOOK_TOKEN", "from-environment")
    client, _ = _client(secret_store=False)
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())

    response = client.post(
        "/webhook/alertmanager",
        json=payload,
        headers={"Authorization": "Bearer from-environment"},
    )

    assert response.status_code == 503


def test_generic_webhook_secret_remains_user_owned_not_system_owned():
    client, session = _client()
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())

    response = _authorized_post(client, payload, token="generic")

    assert response.status_code == 202
    assert session.rows[0].owner_user_id == "tenant-a"
    assert session.rows[0].cluster_id is None


def test_system_identity_is_never_accepted_for_webhook_traffic():
    client, session = _client()
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())

    response = _authorized_post(client, payload, token="system")

    assert response.status_code == 401
    assert session.rows == []


def test_endpoint_hands_normalized_alerts_to_ingestion_seam():
    received = []

    async def ingest(session, alerts):
        received.extend(alerts)
        return []

    client, _ = _client(ingest=ingest)
    payload = json.loads(SCENARIO_FIXTURES[0].read_text())

    response = _authorized_post(client, payload)

    assert response.status_code == 202
    assert len(received) == 1
    assert isinstance(received[0], NormalizedAlert)
    assert received[0].alertname == "KubePodCrashLooping"
