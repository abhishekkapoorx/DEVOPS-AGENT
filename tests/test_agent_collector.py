from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from agent_collector.main import collect_job


def _api_object(value):
    return SimpleNamespace(to_dict=lambda: value)


class FakeCore:
    async def read_namespaced_pod(self, name, namespace):
        return _api_object({
            "metadata": {"name": name},
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True"}],
                "container_statuses": [{
                    "name": "app",
                    "ready": False,
                    "restart_count": 3,
                    "last_state": {"terminated": {
                        "reason": "Error",
                        "finished_at": datetime(2026, 11, 30, tzinfo=timezone.utc),
                    }},
                }],
            },
        })

    async def list_namespaced_pod(self, namespace, label_selector=None):
        return SimpleNamespace(items=[])

    async def list_namespaced_event(self, namespace, field_selector=None):
        return SimpleNamespace(items=[])

    async def read_namespaced_pod_log(self, name, namespace, container, previous, tail_lines):
        return "startup complete"

    async def read_namespaced_service(self, name, namespace):
        return _api_object({"spec": {"selector": {"app": "checkout"}}})

    async def read_namespaced_endpoints(self, name, namespace):
        return _api_object({"subsets": [{"addresses": [{"ip": "10.0.0.5"}]}]})


class FakeApps:
    async def read_namespaced_deployment(self, name, namespace):
        return _api_object({
            "spec": {"template": {"spec": {"containers": [{
                "name": "app",
                "image": "example/checkout:1",
                "env": [{"name": "DATABASE_PASSWORD", "value": "do-not-export"}],
                "resources": {},
            }]}}}
        })

    async def list_namespaced_replica_set(self, namespace, label_selector=None):
        return SimpleNamespace(items=[])


@pytest.mark.asyncio
async def test_collector_returns_bounded_evidence_without_environment_values():
    result = await collect_job(
        FakeCore(),
        FakeApps(),
        {
            "namespace": "payments",
            "workload": "checkout",
            "pod": "checkout-123",
            "service": "checkout",
        },
        {"payments"},
    )

    assert len(result["evidence"]) == 6
    rollout = next(item for item in result["evidence"] if item["source"] == "kubernetes.rollout_history")
    assert rollout["raw"]["containers"][0]["env_keys"] == ["DATABASE_PASSWORD"]
    assert "do-not-export" not in str(result)
    assert result["errors"] == []
    json.dumps(result)


@pytest.mark.asyncio
async def test_collector_refuses_a_job_outside_its_namespace_allowlist():
    with pytest.raises(ValueError, match="outside the collector allowlist"):
        await collect_job(FakeCore(), FakeApps(), {"namespace": "other"}, {"payments"})
