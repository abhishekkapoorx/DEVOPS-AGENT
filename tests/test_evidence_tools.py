from datetime import datetime, timezone
from contextlib import asynccontextmanager
import ast
import json
from pathlib import Path

import pytest

from agent_server.alertmanager import AlertNormalizationContext, normalize_alert
from agent_server.investigations.context import build_context_pack
from agent_server.investigations.evidence import Evidence
from agent_server.investigations.registry import CollectorArgs, ToolRegistry
from agent_server.investigations.redaction import redact_text
from agent_server.tools.collectors.kubernetes_tools import (
    PodEventsTool,
    PodLogsTool,
    NamespaceOverviewTool,
    PodStatusTool,
)


class FakeSession:
    def __init__(self):
        self.rows = []

    def add(self, row):
        self.rows.append(row)

    async def execute(self, statement):
        self.rows.append(statement)

    @asynccontextmanager
    async def begin_nested(self):
        yield


class FakeKube:
    async def read_pod(self, namespace, name):
        return {
            "metadata": {"name": name},
            "status": {
                "phase": "Running",
                "container_statuses": [{"restart_count": 1, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}],
                "conditions": [{"type": "Ready", "status": "False"}],
            },
        }

    async def list_pods(self, namespace, label_selector=None):
        return []


def _alert():
    return normalize_alert(
        {
            "status": "firing",
            "labels": {"alertname": "Test", "namespace": "boutique", "pod": "checkout-abc"},
            "annotations": {"summary": "test", "description": "test"},
            "startsAt": "2026-11-15T09:00:00Z",
            "endsAt": "0001-01-01T00:00:00Z",
        },
        AlertNormalizationContext({}, {}, datetime.now(timezone.utc)),
    )


@pytest.mark.asyncio
async def test_registry_allowlist_and_pod_status_evidence():
    session = FakeSession()
    registry = ToolRegistry([PodStatusTool(FakeKube())], session)

    evidence = await registry.run(
        "kubernetes.pod_status",
        CollectorArgs(investigation_id="i", namespace="boutique", pod="checkout"),
    )

    assert evidence[0].source == "kubernetes.pod_status"
    assert "CrashLoopBackOff" in evidence[0].summary
    assert registry.call_count == 1
    assert session.rows


@pytest.mark.asyncio
async def test_registry_converts_kubernetes_datetime_values_to_json_safe_strings():
    class DateTimeTool:
        name = "test.datetime"
        description = "Return evidence containing an API datetime."
        args_schema = CollectorArgs

        async def run(self, args):
            return [
                Evidence(
                    investigation_id=args.investigation_id,
                    source=self.name,
                    query="test",
                    fetched_at=datetime.now(timezone.utc),
                    summary="timestamp evidence",
                    raw_ref="evidence:test",
                    raw={"creation_timestamp": datetime(2026, 11, 29, tzinfo=timezone.utc)},
                )
            ]

    evidence = await ToolRegistry([DateTimeTool()], FakeSession()).run(
        "test.datetime",
        CollectorArgs(investigation_id="i"),
    )

    assert evidence[0].raw["creation_timestamp"] == "2026-11-29 00:00:00+00:00"
    json.dumps(evidence[0].raw)


@pytest.mark.asyncio
async def test_context_pack_records_collector_failures_without_crashing():
    session = FakeSession()
    registry = ToolRegistry([PodStatusTool(FakeKube())], session, max_calls=1)

    pack = await build_context_pack(_alert(), "i", registry)

    assert pack.evidence
    assert len(pack.collection_errors) == 5
    assert pack.tool_call_count == 1


@pytest.mark.asyncio
async def test_context_pack_includes_kubernetes_api_status_without_response_body():
    class ApiFailure(Exception):
        status = 404
        reason = "Not Found"
        body = "sensitive response content"

    class MissingPodKube(FakeKube):
        async def read_pod(self, namespace, name):
            raise ApiFailure()

    registry = ToolRegistry([PodStatusTool(MissingPodKube())], FakeSession())

    pack = await build_context_pack(_alert(), "i", registry)

    assert pack.collection_errors[0] == {
        "tool": "kubernetes.pod_status",
        "error": "ApiFailure (HTTP 404: Not Found)",
    }
    assert "sensitive response content" not in str(pack.collection_errors)


@pytest.mark.asyncio
async def test_pod_status_falls_back_to_current_workload_pod_when_alert_pod_is_stale():
    class NotFound(Exception):
        status = 404
        reason = "Not Found"

    pod = {
        "metadata": {"name": "checkoutservice-current"},
        "status": {
            "phase": "Running",
            "container_statuses": [{"restart_count": 2, "last_state": {"terminated": {"reason": "Error"}}}],
            "conditions": [{"type": "Ready", "status": "False"}],
        },
    }
    healthy_pod = {
        "metadata": {"name": "checkoutservice-healthy"},
        "status": {
            "phase": "Running",
            "container_statuses": [{"restart_count": 0}],
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }

    class WorkloadKube(FakeKube):
        async def read_pod(self, namespace, name):
            raise NotFound()

        async def list_pods(self, namespace, label_selector=None):
            assert namespace == "boutique"
            assert label_selector == "app=checkoutservice"
            return [healthy_pod, pod]

    evidence = await PodStatusTool(WorkloadKube()).run(
        CollectorArgs(
            investigation_id="i",
            namespace="boutique",
            workload="checkoutservice",
            pod="checkoutservice-old-revision",
        )
    )

    assert evidence[0].query == "pod/boutique/checkoutservice-current"
    assert "restarts=2" in evidence[0].summary


@pytest.mark.asyncio
async def test_pod_status_handles_null_container_state_fields():
    class NullStateKube(FakeKube):
        async def read_pod(self, namespace, name):
            return {
                "metadata": {"name": name},
                "status": {
                    "phase": "Running",
                    "container_statuses": [
                        {"state": None, "last_state": None, "restart_count": None}
                    ],
                },
            }

    evidence = await PodStatusTool(NullStateKube()).run(
        CollectorArgs(
            investigation_id="i",
            namespace="default",
            pod="frontend-current",
        )
    )

    assert "reasons=none; restarts=0" in evidence[0].summary


@pytest.mark.asyncio
async def test_pod_events_falls_back_to_namespace_events_if_alert_pod_has_no_events():
    class EventKube(FakeKube):
        async def list_events(self, namespace, field_selector=None):
            if field_selector:
                return []
            return [{"reason": "BackOff", "message": "container restarting"}]

    evidence = await PodEventsTool(EventKube()).run(
        CollectorArgs(
            investigation_id="i",
            namespace="boutique",
            workload="checkoutservice",
            pod="checkoutservice-stale",
        )
    )

    assert "BackOff: container restarting" in evidence[0].summary
    assert evidence[0].query == "events/boutique/namespace"


@pytest.mark.asyncio
async def test_pod_logs_keep_current_logs_when_previous_container_logs_are_unavailable():
    class NotFound(Exception):
        status = 404
        reason = "Not Found"

    class LogKube(FakeKube):
        async def read_pod(self, namespace, name):
            raise NotFound()

        async def list_pods(self, namespace, label_selector=None):
            return [{
                "metadata": {"name": "checkoutservice-current"},
                "status": {},
            }]

        async def read_pod_log(self, namespace, name, *, container=None, previous=False, tail_lines=200):
            if previous:
                raise NotFound()
            return "startup failed"

    evidence = await PodLogsTool(LogKube()).run(
        CollectorArgs(
            investigation_id="i",
            namespace="boutique",
            workload="checkoutservice",
            pod="checkoutservice-stale",
        )
    )

    assert evidence[0].raw["current"] == "startup failed"
    assert evidence[0].raw["previous"] is None
    assert "previous (HTTP 404: Not Found)" in evidence[0].summary


@pytest.mark.asyncio
async def test_namespace_overview_counts_running_but_unready_pods_as_non_ready():
    class NamespaceKube(FakeKube):
        async def list_pods(self, namespace, label_selector=None):
            return [
                {"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "False"}]}},
                {"status": {"phase": "Pending", "conditions": []}},
                {"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}},
            ]

    evidence = await NamespaceOverviewTool(NamespaceKube()).run(
        CollectorArgs(investigation_id="i", namespace="default")
    )

    assert "pods=3, non_ready=2, ready=1" in evidence[0].summary


def test_redaction_covers_bearer_jwt_and_private_key():
    value = "Bearer abcdefghijklmnopqrstuvwxyz eyJheader.payload.signature -----BEGIN PRIVATE KEY-----secret-----END PRIVATE KEY-----"

    result = redact_text(value)

    assert "abcdefghijklmnopqrstuvwxyz" not in result
    assert "eyJheader" not in result
    assert "REDACTED_PRIVATE_KEY" in result
    assert "secret" not in result


def test_structured_redaction_covers_secret_keys_urls_and_long_blobs():
    from agent_server.investigations.redaction import redact

    value = redact(
        {
            "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE",
            "PASSWORD": "hunter2",
            "url": "postgresql://user:password@example.test/db",
            "blob": "A" * 80,
        }
    )

    assert value["AWS_ACCESS_KEY_ID"] in {"[REDACTED]", "[REDACTED_AWS_KEY]"}
    assert value["PASSWORD"] == "[REDACTED]"
    assert "password" not in value["url"]
    assert "REDACTED_TOKEN" in value["blob"]


def test_kubernetes_collectors_contain_no_write_operations():
    forbidden = {"exec", "connect", "scale"}
    violations = []
    for path in Path("agent_server/tools/collectors").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                name = node.func.attr
                if name in forbidden or name.startswith(("create_", "patch_", "delete_", "replace_")):
                    violations.append(f"{path}:{node.lineno}:{name}")
    assert violations == []
