"""Deterministic Kubernetes evidence collectors."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from agent_server.alertmanager import NormalizedAlert
from agent_server.investigations.evidence import Evidence
from agent_server.investigations.registry import CollectorArgs
from agent_server.investigations.redaction import redact
from agent_server.tools.collectors.kubernetes import ReadOnlyKube


def _evidence(args: CollectorArgs, source: str, query: str, summary: str, raw: Any, *, truncated=False) -> Evidence:
    return Evidence(
        investigation_id=args.investigation_id,
        source=source,
        query=query,
        fetched_at=datetime.now(timezone.utc),
        summary=summary,
        raw_ref=f"evidence:{args.investigation_id}:{source}",
        raw=redact(raw),
        truncated=truncated,
    )


def _ready_pods(pods: list[dict[str, Any]]) -> int:
    return sum(
        1
        for pod in pods
        for condition in pod.get("status", {}).get("conditions", [])
        if condition.get("type") == "Ready" and condition.get("status") == "True"
    )


def _pod_priority(pod: dict[str, Any]) -> tuple[bool, int]:
    status = pod.get("status", {})
    ready = any(
        condition.get("type") == "Ready" and condition.get("status") == "True"
        for condition in (status.get("conditions") or [])
    )
    restarts = sum(
        item.get("restart_count") or 0
        for item in (status.get("container_statuses") or [])
    )
    return not ready, restarts


async def _pod_for_alert(
    kube: ReadOnlyKube, args: CollectorArgs
) -> tuple[str | None, dict[str, Any] | None]:
    if not args.namespace:
        return None, None

    missing_pod_error = None
    if args.pod:
        try:
            return args.pod, await kube.read_pod(args.namespace, args.pod)
        except Exception as exc:
            if getattr(exc, "status", None) != 404 or not args.workload:
                raise
            missing_pod_error = exc

    if not args.workload:
        if missing_pod_error:
            raise missing_pod_error
        return None, None

    pods = await kube.list_pods(args.namespace, f"app={args.workload}")
    if pods:
        pod = max(pods, key=_pod_priority)
        name = pod.get("metadata", {}).get("name")
        if name:
            return name, pod
    if missing_pod_error:
        raise missing_pod_error
    return None, None


def _failure_summary(exc: Exception) -> str:
    status = getattr(exc, "status", None)
    if isinstance(status, int) and 100 <= status <= 599:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, str):
            reason = " ".join(reason.split())[:100]
        return f"HTTP {status}{': ' + reason if reason else ''}"
    return type(exc).__name__


class PodStatusTool:
    name = "kubernetes.pod_status"
    description = "Read pod phase, conditions, container states, restarts, and resources."
    args_schema = CollectorArgs

    def __init__(self, kube: ReadOnlyKube) -> None:
        self.kube = kube

    async def run(self, args: CollectorArgs) -> list[Evidence]:
        if not args.namespace:
            return []
        pod_name, pod = await _pod_for_alert(self.kube, args)
        if not pod_name or pod is None:
            return []
        status = pod.get("status", {})
        phase = status.get("phase", "Unknown")
        containers = status.get("container_statuses") or []
        reasons = [
            ((item.get("state") or {}).get("waiting") or {}).get("reason")
            or ((item.get("last_state") or {}).get("terminated") or {}).get("reason")
            for item in containers
        ]
        summary = f"pod {pod_name} phase={phase}; reasons={','.join(item for item in reasons if item) or 'none'}; restarts={sum(item.get('restart_count') or 0 for item in containers)}"
        return [_evidence(args, self.name, f"pod/{args.namespace}/{pod_name}", summary, pod)]


class PodEventsTool:
    name = "kubernetes.events"
    description = "Read pod and namespace events in chronological order."
    args_schema = CollectorArgs

    def __init__(self, kube: ReadOnlyKube) -> None:
        self.kube = kube

    async def run(self, args: CollectorArgs) -> list[Evidence]:
        if not args.namespace:
            return []
        selector = f"involvedObject.name={args.pod}" if args.pod else None
        query_target = args.pod or "namespace"
        events = await self.kube.list_events(args.namespace, selector)
        if not events and selector:
            events = await self.kube.list_events(args.namespace)
            query_target = "namespace"
        events.sort(
            key=lambda item: str(
                item.get("last_timestamp") or item.get("event_time") or ""
            )
        )
        recent = events[-20:]
        summary = "; ".join(
            f"{event.get('reason', 'Unknown')}: {event.get('message', '')}" for event in recent
        ) or "no matching Kubernetes events"
        return [_evidence(args, self.name, f"events/{args.namespace}/{query_target}", summary, recent)]


class PodLogsTool:
    name = "kubernetes.logs"
    description = "Read bounded current and previous pod logs."
    args_schema = CollectorArgs

    def __init__(self, kube: ReadOnlyKube) -> None:
        self.kube = kube

    async def run(self, args: CollectorArgs) -> list[Evidence]:
        if not args.namespace or not args.pod:
            return []
        pod_name, _pod = await _pod_for_alert(self.kube, args)
        if not pod_name:
            return []

        logs: dict[str, str | None] = {"current": None, "previous": None}
        failures = []
        for log_type, previous in (("current", False), ("previous", True)):
            try:
                logs[log_type] = await self.kube.read_pod_log(
                    args.namespace,
                    pod_name,
                    container=args.container,
                    previous=previous,
                    tail_lines=200,
                )
            except Exception as exc:
                failures.append((log_type, exc))
        if all(value is None for value in logs.values()):
            raise failures[0][1]

        summary = (
            f"logs for {pod_name}: "
            f"current_lines={len((logs['current'] or '').splitlines())}, "
            f"previous_lines={len((logs['previous'] or '').splitlines())}"
        )
        if failures:
            summary += "; unavailable: " + ", ".join(
                f"{log_type} ({_failure_summary(exc)})" for log_type, exc in failures
            )
        return [_evidence(args, self.name, f"logs/{args.namespace}/{pod_name}", summary, logs)]


class WorkloadRolloutTool:
    name = "kubernetes.rollout_history"
    description = "Read deployment template, ReplicaSet revisions, images, env keys, resources, and probes."
    args_schema = CollectorArgs

    def __init__(self, kube: ReadOnlyKube) -> None:
        self.kube = kube

    async def run(self, args: CollectorArgs) -> list[Evidence]:
        if not args.namespace or not args.workload:
            return []
        deployment = await self.kube.read_deployment(args.namespace, args.workload)
        replicasets = await self.kube.list_replicasets(args.namespace, f"app={args.workload}")
        template = deployment.get("spec", {}).get("template", {})
        spec = template.get("spec", {})
        containers = spec.get("containers", [])
        description = []
        for container in containers:
            env = [item.get("name") for item in container.get("env", [])]
            description.append(
                f"{container.get('name')}: image={container.get('image')}; env_keys={','.join(item for item in env if item)}; resources={container.get('resources', {})}; probes={container.get('readiness_probe', {})}"
            )
        summary = f"deployment {args.workload} template: {' | '.join(description)}; replicasets={len(replicasets)}"
        return [_evidence(args, self.name, f"deployment/{args.namespace}/{args.workload}", summary, {"deployment": deployment, "replicasets": replicasets})]


class ServiceEndpointsTool:
    name = "kubernetes.endpoints"
    description = "Read Service selectors, endpoint readiness, and selector mismatch signals."
    args_schema = CollectorArgs

    def __init__(self, kube: ReadOnlyKube) -> None:
        self.kube = kube

    async def run(self, args: CollectorArgs) -> list[Evidence]:
        if not args.namespace:
            return []
        service_name = args.service or args.workload
        if not service_name:
            return []
        service = await self.kube.read_service(args.namespace, service_name)
        endpoints = await self.kube.read_endpoints(args.namespace, service_name)
        subsets = endpoints.get("subsets", []) or []
        ready = sum(len(item.get("addresses", [])) for item in subsets)
        not_ready = sum(len(item.get("not_ready_addresses", [])) for item in subsets)
        selector = service.get("spec", {}).get("selector", {})
        mismatch = ready == 0
        summary = f"service {service_name}: selector={selector}; ready_endpoints={ready}; not_ready_endpoints={not_ready}; selector_mismatch={mismatch}"
        return [_evidence(args, self.name, f"service/{args.namespace}/{service_name}", summary, {"service": service, "endpoints": endpoints})]


class NamespaceOverviewTool:
    name = "kubernetes.namespace_overview"
    description = "Read non-ready pods in the investigation namespace."
    args_schema = CollectorArgs

    def __init__(self, kube: ReadOnlyKube) -> None:
        self.kube = kube

    async def run(self, args: CollectorArgs) -> list[Evidence]:
        if not args.namespace:
            return []
        pods = await self.kube.list_pods(args.namespace)
        non_ready = [
            pod
            for pod in pods
            if pod.get("status", {}).get("phase") != "Running"
            or not any(
                condition.get("type") == "Ready" and condition.get("status") == "True"
                for condition in (pod.get("status", {}).get("conditions") or [])
            )
        ]
        summary = f"namespace {args.namespace}: pods={len(pods)}, non_ready={len(non_ready)}, ready={_ready_pods(pods)}"
        return [_evidence(args, self.name, f"namespace/{args.namespace}", summary, non_ready)]


def default_kubernetes_tools(kube: ReadOnlyKube) -> list[Any]:
    return [
        PodStatusTool(kube),
        PodEventsTool(kube),
        PodLogsTool(kube),
        WorkloadRolloutTool(kube),
        ServiceEndpointsTool(kube),
        NamespaceOverviewTool(kube),
    ]


__all__ = ["default_kubernetes_tools"]
