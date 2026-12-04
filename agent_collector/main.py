"""Poll the hosted service and return bounded, allow-listed Kubernetes evidence."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import json
import logging
import os
import signal
from typing import Any

import httpx
from kubernetes_asyncio import client, config


logger = logging.getLogger("agent_collector")
SOURCES = (
    "kubernetes.pod_status",
    "kubernetes.events",
    "kubernetes.logs",
    "kubernetes.rollout_history",
    "kubernetes.endpoints",
    "kubernetes.namespace_overview",
)


def _ready(pod: dict[str, Any]) -> bool:
    return any(
        condition.get("type") == "Ready" and condition.get("status") == "True"
        for condition in (pod.get("status", {}).get("conditions") or [])
    )


def _pod_projection(pod: dict[str, Any]) -> dict[str, Any]:
    status = pod.get("status", {})
    return {
        "name": pod.get("metadata", {}).get("name"),
        "phase": status.get("phase"),
        "conditions": [
            {key: item.get(key) for key in ("type", "status", "reason", "message") if item.get(key) is not None}
            for item in (status.get("conditions") or [])
        ],
        "container_statuses": [
            {
                key: item.get(key)
                for key in ("name", "ready", "restart_count", "state", "last_state")
                if item.get(key) is not None
            }
            for item in (status.get("container_statuses") or [])
        ],
        "ready": _ready(pod),
    }


def _container_projection(container: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": container.get("name"),
        "image": container.get("image"),
        "env_keys": sorted(
            item.get("name") for item in (container.get("env") or []) if item.get("name")
        ),
        "resources": container.get("resources", {}),
        "readiness_probe": container.get("readiness_probe"),
        "liveness_probe": container.get("liveness_probe"),
    }


def _json_safe(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Unsupported Kubernetes evidence value: {type(value).__name__}")


async def collect_job(core: Any, apps: Any, job: dict[str, Any], namespaces: set[str]) -> dict[str, Any]:
    namespace = job.get("namespace")
    if namespace not in namespaces:
        raise ValueError("job namespace is outside the collector allowlist")
    workload = job.get("workload")
    pod_name = job.get("pod")
    evidence: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    async def collect(source: str, operation):
        try:
            summary, query, raw = await operation()
            evidence.append({
                "source": source,
                "query": query,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "summary": summary[:4000],
                "raw": raw,
            })
        except Exception as exc:
            errors.append({"source": source, "error": type(exc).__name__})

    async def pod_status():
        nonlocal pod_name
        if pod_name:
            pod = (await core.read_namespaced_pod(name=pod_name, namespace=namespace)).to_dict()
        elif workload:
            pods = (await core.list_namespaced_pod(namespace, label_selector=f"app={workload}")).items
            if not pods:
                return "no matching pod", f"pod/{namespace}/{workload}", {}
            pod_obj = max(pods, key=lambda item: (not any(
                condition.type == "Ready" and condition.status == "True"
                for condition in (item.status.conditions or [])
            ), sum(status.restart_count or 0 for status in (item.status.container_statuses or []))))
            pod = pod_obj.to_dict()
            pod_name = pod.get("metadata", {}).get("name")
        else:
            return "alert has no pod or workload identity", f"pod/{namespace}", {}
        projected = _pod_projection(pod)
        statuses = projected["container_statuses"]
        reasons = [
            ((item.get("state") or {}).get("waiting") or {}).get("reason")
            or ((item.get("last_state") or {}).get("terminated") or {}).get("reason")
            for item in statuses
        ]
        summary = f"pod {pod_name} phase={projected['phase']}; ready={projected['ready']}; restarts={sum(item.get('restart_count') or 0 for item in statuses)}; reasons={','.join(item for item in reasons if item) or 'none'}"
        return summary, f"pod/{namespace}/{pod_name}", projected

    async def pod_events():
        selector = f"involvedObject.name={pod_name}" if pod_name else None
        result = await core.list_namespaced_event(namespace, field_selector=selector)
        events = sorted(result.items, key=lambda item: str(item.last_timestamp or item.event_time or ""))[-20:]
        projected = [
            {"reason": item.reason, "message": item.message, "type": item.type,
             "count": item.count, "last_timestamp": str(item.last_timestamp or item.event_time or "")}
            for item in events
        ]
        summary = "; ".join(f"{item.get('reason') or 'Unknown'}: {item.get('message') or ''}" for item in projected) or "no matching Kubernetes events"
        return summary, f"events/{namespace}/{pod_name or 'namespace'}", projected

    async def pod_logs():
        if not pod_name:
            return "alert has no pod identity; logs not requested", f"logs/{namespace}", {}
        values = {"current": None, "previous": None}
        for key, previous in (("current", False), ("previous", True)):
            try:
                values[key] = await core.read_namespaced_pod_log(
                    name=pod_name,
                    namespace=namespace,
                    container=job.get("container"),
                    previous=previous,
                    tail_lines=200,
                )
            except Exception as exc:
                errors.append({"source": "kubernetes.logs", "error": type(exc).__name__})
        summary = f"logs for {pod_name}: current_lines={len((values['current'] or '').splitlines())}, previous_lines={len((values['previous'] or '').splitlines())}"
        return summary, f"logs/{namespace}/{pod_name}", values

    async def rollout():
        if not workload:
            return "alert has no workload identity", f"deployment/{namespace}", {}
        deployment = (await apps.read_namespaced_deployment(workload, namespace)).to_dict()
        template = deployment.get("spec", {}).get("template", {})
        containers = template.get("spec", {}).get("containers", [])
        replicasets = (await apps.list_namespaced_replica_set(namespace, label_selector=f"app={workload}")).items
        revisions = [
            {"name": item.metadata.name, "revision": (item.metadata.annotations or {}).get("deployment.kubernetes.io/revision")}
            for item in replicasets
        ]
        projected = {"containers": [_container_projection(item) for item in containers], "replicasets": revisions}
        summary = f"deployment {workload}: containers={len(containers)}; replicasets={len(revisions)}"
        return summary, f"deployment/{namespace}/{workload}", projected

    async def endpoints():
        service_name = job.get("service") or workload
        if not service_name:
            return "alert has no service or workload identity", f"service/{namespace}", {}
        service = (await core.read_namespaced_service(service_name, namespace)).to_dict()
        endpoint = (await core.read_namespaced_endpoints(service_name, namespace)).to_dict()
        ready = sum(len(item.get("addresses", [])) for item in (endpoint.get("subsets") or []))
        not_ready = sum(len(item.get("not_ready_addresses", [])) for item in (endpoint.get("subsets") or []))
        projected = {
            "selector": service.get("spec", {}).get("selector", {}),
            "ready_endpoints": ready,
            "not_ready_endpoints": not_ready,
        }
        return f"service {service_name}: ready_endpoints={ready}; not_ready_endpoints={not_ready}; selector_mismatch={ready == 0}", f"service/{namespace}/{service_name}", projected

    async def namespace_overview():
        pods = (await core.list_namespaced_pod(namespace)).items
        projected = [_pod_projection(item.to_dict()) for item in pods]
        non_ready = sum(not item["ready"] for item in projected)
        return f"namespace {namespace}: pods={len(projected)}, non_ready={non_ready}, ready={len(projected)-non_ready}", f"namespace/{namespace}", [item for item in projected if not item["ready"]]

    await collect("kubernetes.pod_status", pod_status)
    await collect("kubernetes.events", pod_events)
    await collect("kubernetes.logs", pod_logs)
    await collect("kubernetes.rollout_history", rollout)
    await collect("kubernetes.endpoints", endpoints)
    await collect("kubernetes.namespace_overview", namespace_overview)
    return _json_safe({"evidence": evidence, "errors": errors})


async def run(stopping: asyncio.Event) -> None:
    api_url = os.environ["DEVOPS_AGENT_API_URL"].rstrip("/")
    cluster_id = os.environ["DEVOPS_AGENT_CLUSTER_ID"]
    token = os.environ["DEVOPS_AGENT_COLLECTOR_TOKEN"]
    namespaces = set(json.loads(os.environ["DEVOPS_AGENT_NAMESPACES"]))
    if not namespaces:
        raise RuntimeError("DEVOPS_AGENT_NAMESPACES must contain at least one namespace")
    if os.getenv("DEVOPS_AGENT_LOCAL_RUNNER") == "1":
        await config.load_kube_config(
            config_file=os.getenv("DEVOPS_AGENT_KUBECONFIG") or None
        )
    else:
        await config.load_incluster_config()
    core = client.CoreV1Api()
    apps = client.AppsV1Api()
    async with httpx.AsyncClient(
        base_url=api_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(30.0, connect=10.0),
    ) as http:
        while not stopping.is_set():
            try:
                response = await http.get("/v1/collector/jobs/next")
                response.raise_for_status()
                job = response.json().get("job")
                if job is None:
                    await asyncio.sleep(3)
                    continue
                if job.get("cluster_id") != cluster_id:
                    raise RuntimeError("server returned a job for a different cluster")
                try:
                    result = await asyncio.wait_for(
                        collect_job(core, apps, job, namespaces), timeout=25
                    )
                except asyncio.TimeoutError:
                    result = {
                        "evidence": [],
                        "errors": [
                            {"source": source, "error": "collection_timeout"}
                            for source in SOURCES
                        ],
                    }
                upload = await http.post(f"/v1/collector/jobs/{job['id']}/result", json=result)
                upload.raise_for_status()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("collector request failed: %s", type(exc).__name__)
                await asyncio.sleep(5)
    await core.api_client.close()
    await apps.api_client.close()


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    stopping = asyncio.Event()
    loop = asyncio.new_event_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, stopping.set)
        except NotImplementedError:
            pass
    loop.run_until_complete(run(stopping))


if __name__ == "__main__":
    main()
