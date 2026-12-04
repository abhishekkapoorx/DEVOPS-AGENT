"""Phase D deterministic investigation runner."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import asyncio
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from agent_server.alertmanager import NormalizedAlert
from agent_server.integrations import SlackDestinationResolver
from agent_server.investigations.analysis import analyze_context
from agent_server.investigations.evidence import ContextPack, Evidence
from agent_server.investigations.llm import LLMClient, LLMBudget
from agent_server.investigations.slack import (
    SlackDeliveryError,
    SlackPoster,
    build_analyzed_briefing,
    build_deterministic_briefing,
)
from agent_server.persistence.postgres import (
    AlertRow,
    AuditLogRow,
    CollectorJobRow,
    InvestigationRow,
    InvestigationRunRow,
    KubernetesClusterRow,
)


logger = logging.getLogger(__name__)
COLLECTOR_WAIT_SECONDS = 45


def _llm_failure_reason(exc: Exception) -> str:
    known_failures = {
        "LLM token budget exceeded": "token budget exceeded (LLM_MAX_TOKENS)",
        "LLM cost budget exceeded": "cost budget exceeded (LLM_MAX_COST_USD)",
    }
    detail = known_failures.get(str(exc))
    if detail is not None:
        return f"LLM analysis failed: {detail}"
    if isinstance(exc, TimeoutError):
        return "LLM analysis failed: timed out (LLM_TIMEOUT_SECONDS)"
    return f"LLM analysis failed: {type(exc).__name__}"


class InvestigationRunner:
    """Request cluster evidence remotely, analyze it, and post the fallback briefing."""

    def __init__(
        self,
        sessions: Any,
        *,
        slack: SlackPoster | None = None,
        slack_destination: SlackDestinationResolver | None = None,
        llm_client: LLMClient | None = None,
        llm_budget: LLMBudget | None = None,
    ) -> None:
        self.sessions = sessions
        self.slack = slack
        self.slack_destination = slack_destination
        self.llm_client = llm_client
        self.llm_budget = llm_budget or LLMBudget()

    async def _slack_webhook_url(self, owner_user_id: str) -> str | None:
        if self.slack_destination is not None:
            return await self.slack_destination.webhook_url_for(owner_user_id)
        return self.slack.webhook_url if self.slack else None

    async def _wait_for_collector_result(
        self, alert: NormalizedAlert, investigation: InvestigationRow, job_id: str
    ) -> ContextPack:
        deadline = time.monotonic() + COLLECTOR_WAIT_SECONDS
        result: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            async with self.sessions() as session:
                job = await session.scalar(
                    select(CollectorJobRow).where(
                        CollectorJobRow.id == job_id,
                        CollectorJobRow.owner_user_id == investigation.owner_user_id,
                        CollectorJobRow.cluster_id == investigation.cluster_id,
                    )
                )
                if job is not None and job.status == "completed":
                    result = job.result or {}
                    break
                if job is not None and job.status in {"failed", "expired"}:
                    result = {
                        "errors": [{
                            "tool": "kubernetes.collector",
                            "error": job.error or job.status,
                        }]
                    }
                    break
            await asyncio.sleep(0.5)

        if result is None:
            result = {"errors": [{"tool": "kubernetes.collector", "error": "collector timed out or is offline"}]}
            async with self.sessions() as session:
                job = await session.scalar(
                    select(CollectorJobRow).where(
                        CollectorJobRow.id == job_id,
                        CollectorJobRow.owner_user_id == investigation.owner_user_id,
                        CollectorJobRow.cluster_id == investigation.cluster_id,
                    )
                )
                if job is not None and job.status in {"pending", "claimed"}:
                    job.status = "expired"
                    job.error = "collector_timeout"
                    job.completed_at = datetime.now(timezone.utc)
                    await session.commit()

        return ContextPack(
            investigation_id=investigation.id,
            alertname=alert.alertname,
            namespace=alert.namespace,
            workload=alert.workload,
            severity=alert.severity,
            summary=alert.summary,
            evidence=[Evidence.model_validate(item) for item in result.get("evidence", [])],
            collection_errors=list(result.get("errors", [])),
            tool_call_count=6,
        )

    async def __call__(self, investigation: InvestigationRow) -> None:
        collector_job_id: str | None = None
        collection_setup_error = "no registered cluster or namespace is associated with this alert"
        async with self.sessions() as session:
            alert_row = await session.scalar(
                select(AlertRow)
                .where(AlertRow.investigation_id == investigation.id)
                .order_by(AlertRow.received_at.desc())
            )
            if alert_row is None:
                raise RuntimeError("investigation has no alert")
            alert = NormalizedAlert(
                source=alert_row.source,
                source_fingerprint=alert_row.source_fingerprint,
                owner_user_id=getattr(alert_row, "owner_user_id", investigation.owner_user_id),
                cluster_id=getattr(alert_row, "cluster_id", getattr(investigation, "cluster_id", None)),
                alertname=alert_row.alertname,
                severity=alert_row.severity,
                status=alert_row.status,
                namespace=alert_row.namespace,
                workload=alert_row.workload,
                pod=alert_row.pod,
                container=getattr(alert_row, "container", None),
                service=getattr(alert_row, "service", None),
                summary=alert_row.summary,
                description=alert_row.description,
                labels=alert_row.labels,
                annotations=alert_row.annotations,
                started_at=alert_row.started_at,
                ended_at=alert_row.ended_at,
                received_at=alert_row.received_at,
                raw=alert_row.raw,
            )
            cluster_id = getattr(investigation, "cluster_id", None)
            if cluster_id and alert.namespace:
                cluster = await session.scalar(
                    select(KubernetesClusterRow).where(
                        KubernetesClusterRow.id == cluster_id,
                        KubernetesClusterRow.owner_user_id == investigation.owner_user_id,
                        KubernetesClusterRow.revoked_at.is_(None),
                    )
                )
                if cluster is None:
                    collection_setup_error = "registered cluster is missing or revoked"
                elif alert.namespace not in cluster.namespaces:
                    collection_setup_error = "alert namespace is outside the registered allowlist"
                else:
                    collection_setup_error = ""
            if cluster_id and alert.namespace and not collection_setup_error:
                now = datetime.now(timezone.utc)
                collector_job_id = uuid4().hex
                session.add(
                    CollectorJobRow(
                        id=collector_job_id,
                        owner_user_id=investigation.owner_user_id,
                        cluster_id=cluster_id,
                        investigation_id=investigation.id,
                        namespace=alert.namespace,
                        workload=alert.workload,
                        pod=alert.pod,
                        container=alert.container,
                        service=alert.service,
                        status="pending",
                        expires_at=now + timedelta(seconds=COLLECTOR_WAIT_SECONDS),
                        created_at=now,
                    )
                )
                session.add(
                    AuditLogRow(
                        ts=now,
                        actor="investigation-worker",
                        action="collector_job_created",
                        object_type="collector_job",
                        object_id=collector_job_id,
                        details={
                            "investigation_id": investigation.id,
                            "cluster_id": cluster_id,
                            "namespace": alert.namespace,
                        },
                    )
                )
            await session.commit()

        if collector_job_id:
            pack = await self._wait_for_collector_result(alert, investigation, collector_job_id)
        else:
            pack = ContextPack(
                investigation_id=investigation.id,
                alertname=alert.alertname,
                namespace=alert.namespace,
                workload=alert.workload,
                severity=alert.severity,
                summary=alert.summary,
                collection_errors=[{
                    "tool": "kubernetes.collector",
                    "error": collection_setup_error,
                }],
            )

        analyzed = None
        degraded_reason = None
        if self.llm_client is not None:
            try:
                analyzed = await analyze_context(pack, self.llm_client, budget=self.llm_budget)
                if analyzed.verifier.claims_kept == 0:
                    degraded_reason = "verifier dropped every model claim"
            except Exception as exc:
                degraded_reason = _llm_failure_reason(exc)
        else:
            degraded_reason = "LLM analysis is not configured"

        async with self.sessions() as session:
            row = await session.scalar(
                select(InvestigationRow).where(InvestigationRow.id == investigation.id)
            )
            if row is not None:
                if analyzed is not None and degraded_reason is None:
                    row.result = {
                        "hypotheses": [item.model_dump() | {"confidence": confidence.level, "confidence_reasons": confidence.reasons} for item, confidence in analyzed.ranked],
                    }
                    row.verifier_report = analyzed.verifier.model_dump()
                    row.status = "completed"
                    session.add(
                        AuditLogRow(
                            ts=datetime.now(timezone.utc),
                            actor="investigation-worker",
                            action="llm_completed",
                            object_type="investigation",
                            object_id=row.id,
                            details={"model": analyzed.llm_result.model, "cost_usd": analyzed.llm_result.cost_usd},
                        )
                    )
                    session.add(
                        InvestigationRunRow(
                            investigation_id=row.id,
                            model=analyzed.llm_result.model,
                            prompt_hash=analyzed.prompt_hash,
                            tokens_in=analyzed.llm_result.tokens_in,
                            tokens_out=analyzed.llm_result.tokens_out,
                            cost_usd=analyzed.llm_result.cost_usd,
                            latency_ms=analyzed.llm_result.latency_ms,
                            tool_call_count=pack.tool_call_count,
                            outcome="completed",
                            created_at=datetime.now(timezone.utc),
                        )
                    )
                else:
                    row.status = "completed_degraded"
                    row.result = {"fallback": "deterministic_context_pack", "reason": degraded_reason}
                    row.verifier_report = analyzed.verifier.model_dump() if analyzed else None
                    session.add(
                        AuditLogRow(
                            ts=datetime.now(timezone.utc),
                            actor="investigation-worker",
                            action="llm_degraded",
                            object_type="investigation",
                            object_id=row.id,
                            details={"reason": degraded_reason},
                        )
                    )
                    session.add(
                        InvestigationRunRow(
                            investigation_id=row.id,
                            model=analyzed.llm_result.model if analyzed else "none",
                            prompt_hash="",
                            tokens_in=analyzed.llm_result.tokens_in if analyzed else 0,
                            tokens_out=analyzed.llm_result.tokens_out if analyzed else 0,
                            cost_usd=analyzed.llm_result.cost_usd if analyzed else 0,
                            latency_ms=analyzed.llm_result.latency_ms if analyzed else 0,
                            tool_call_count=pack.tool_call_count,
                            outcome="degraded",
                            created_at=datetime.now(timezone.utc),
                        )
                    )
                await session.commit()

        if investigation.slack_posted_at is None:
            if analyzed is not None and degraded_reason is None:
                message = build_analyzed_briefing(
                    pack,
                    analyzed.ranked,
                    analyzed.verifier,
                    occurrence_count=investigation.occurrence_count,
                )
            else:
                message = build_deterministic_briefing(
                    pack,
                    occurrence_count=investigation.occurrence_count,
                    status="Degraded: deterministic context pack",
                    reason=degraded_reason,
                )
            webhook_url = await self._slack_webhook_url(investigation.owner_user_id)
            delivered = False
            if webhook_url:
                poster = (
                    self.slack
                    if self.slack is not None and self.slack.webhook_url == webhook_url
                    else SlackPoster(webhook_url)
                )
                try:
                    delivered = await poster.post_text(message)
                except SlackDeliveryError as error:
                    logger.warning("Slack delivery failed for investigation %s: %s", investigation.id, error)
            else:
                logger.info(
                    "Slack integration is not enabled for owner %s; briefing:\n%s",
                    investigation.owner_user_id,
                    message,
                )
            if delivered:
                reason = None
            elif not webhook_url:
                reason = "integration_not_configured"
            else:
                reason = "delivery_failed"
            async with self.sessions() as session:
                row = await session.scalar(
                    select(InvestigationRow).where(InvestigationRow.id == investigation.id)
                )
                if row is not None:
                    ts = datetime.now(timezone.utc)
                    if delivered:
                        row.slack_posted_at = ts
                    session.add(
                        AuditLogRow(
                            ts=ts,
                            actor="investigation-worker",
                            action="slack_posted" if delivered else "slack_skipped",
                            object_type="investigation",
                            object_id=row.id,
                            details={"delivered": delivered, "reason": reason},
                        )
                    )
                    await session.commit()


__all__ = ["InvestigationRunner"]
