"""Authenticated, tenant-bound API for outbound Kubernetes collectors."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import or_, select

from agent_server.investigations.redaction import (
    canonical_redacted_json,
    redact,
    redact_text,
)
from agent_server.persistence.postgres import (
    AuditLogRow,
    CollectorJobRow,
    InvestigationEvidenceRow,
    KubernetesClusterRow,
)
from agent_server.persistence.secrets import SecretRepository


MAX_RESULT_BYTES = 32_000
MAX_REQUEST_BYTES = 64_000
ALLOWED_SOURCES = {
    "kubernetes.pod_status",
    "kubernetes.events",
    "kubernetes.logs",
    "kubernetes.rollout_history",
    "kubernetes.endpoints",
    "kubernetes.namespace_overview",
}


class CollectorEvidenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal[
        "kubernetes.pod_status",
        "kubernetes.events",
        "kubernetes.logs",
        "kubernetes.rollout_history",
        "kubernetes.endpoints",
        "kubernetes.namespace_overview",
    ]
    query: str = Field(min_length=1, max_length=512)
    fetched_at: datetime
    summary: str = Field(max_length=4_000)
    raw: dict | list | str | None = None
    truncated: bool = False


class CollectorErrorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal[
        "kubernetes.pod_status",
        "kubernetes.events",
        "kubernetes.logs",
        "kubernetes.rollout_history",
        "kubernetes.endpoints",
        "kubernetes.namespace_overview",
    ]
    error: str = Field(min_length=1, max_length=128)


class CollectorResultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence: list[CollectorEvidenceInput] = Field(max_length=6)
    errors: list[CollectorErrorInput] = Field(default_factory=list, max_length=6)


def _bearer(authorization: str | None) -> str:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Collector bearer credential required")
    return token


def create_collector_router(*, sessions: Any, secret_repository: SecretRepository) -> APIRouter:
    router = APIRouter(prefix="/v1/collector", tags=["Kubernetes collector"])

    async def authenticate(authorization: str | None) -> KubernetesClusterRow:
        cluster = await secret_repository.authenticate_kubernetes_connector(_bearer(authorization))
        if cluster is None:
            raise HTTPException(status_code=401, detail="Invalid or revoked collector credential")
        return cluster

    @router.get("/jobs/next")
    async def next_job(
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        cluster = await authenticate(authorization)
        now = datetime.now(timezone.utc)
        async with sessions() as session:
            job = await session.scalar(
                select(CollectorJobRow)
                .where(
                    CollectorJobRow.cluster_id == cluster.id,
                    CollectorJobRow.owner_user_id == cluster.owner_user_id,
                    or_(
                        CollectorJobRow.status == "pending",
                        (CollectorJobRow.status == "claimed")
                        & (CollectorJobRow.claimed_at < now - timedelta(seconds=30)),
                    ),
                    CollectorJobRow.expires_at > now,
                )
                .order_by(CollectorJobRow.created_at)
                .with_for_update(skip_locked=True)
            )
            if job is None:
                return {"job": None}
            if not job.namespace or job.namespace not in cluster.namespaces:
                job.status = "failed"
                job.error = "namespace_not_allowed"
                job.completed_at = now
                await session.commit()
                return {"job": None}
            job.status = "claimed"
            job.claimed_at = now
            await session.commit()
            return {
                "job": {
                    "id": job.id,
                    "cluster_id": cluster.id,
                    "investigation_id": job.investigation_id,
                    "namespace": job.namespace,
                    "workload": job.workload,
                    "pod": job.pod,
                    "container": job.container,
                    "service": job.service,
                    "collectors": sorted(ALLOWED_SOURCES),
                    "expires_at": job.expires_at.isoformat(),
                }
            }

    @router.post("/jobs/{job_id}/result", status_code=status.HTTP_202_ACCEPTED)
    async def submit_result(
        job_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        cluster = await authenticate(authorization)
        declared_length = request.headers.get("content-length")
        if declared_length:
            try:
                declared_size = int(declared_length)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc
            if declared_size > MAX_REQUEST_BYTES:
                raise HTTPException(status_code=413, detail="Collector result is too large")
        parts: list[bytes] = []
        total = 0
        async for part in request.stream():
            total += len(part)
            if total > MAX_REQUEST_BYTES:
                raise HTTPException(status_code=413, detail="Collector result is too large")
            parts.append(part)
        try:
            body = CollectorResultInput.model_validate_json(b"".join(parts))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="Invalid collector result") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid collector result JSON") from exc

        now = datetime.now(timezone.utc)
        evidence_data = [item.model_dump(mode="json") for item in body.evidence]
        serialized = canonical_redacted_json(evidence_data)
        if len(serialized.encode("utf-8")) > MAX_RESULT_BYTES:
            raise HTTPException(status_code=413, detail="Collector evidence exceeds the output limit")

        async with sessions() as session:
            job = await session.scalar(
                select(CollectorJobRow)
                .where(
                    CollectorJobRow.id == job_id,
                    CollectorJobRow.cluster_id == cluster.id,
                    CollectorJobRow.owner_user_id == cluster.owner_user_id,
                    CollectorJobRow.status == "claimed",
                    CollectorJobRow.expires_at > now,
                )
                .with_for_update()
            )
            if job is None:
                completed = await session.scalar(
                    select(CollectorJobRow).where(
                        CollectorJobRow.id == job_id,
                        CollectorJobRow.cluster_id == cluster.id,
                        CollectorJobRow.owner_user_id == cluster.owner_user_id,
                        CollectorJobRow.status == "completed",
                    )
                )
                if completed is not None:
                    return {"status": "accepted"}
                raise HTTPException(status_code=404, detail="Collector job is not pending")
            if job.namespace not in cluster.namespaces:
                raise HTTPException(status_code=403, detail="Job namespace is not allowed")

            stored_evidence = []
            for item in body.evidence:
                redacted = redact(item.raw)
                canonical = canonical_redacted_json(redacted)
                safe_query = redact_text(item.query)
                query_hash = hashlib.sha256(
                    f"{job.id}:{safe_query}".encode("utf-8")
                ).hexdigest()
                evidence_id = f"ev-{uuid4().hex[:12]}"
                evidence_row = InvestigationEvidenceRow(
                    id=evidence_id,
                    cluster_id=cluster.id,
                    investigation_id=job.investigation_id,
                    source=item.source,
                    query=safe_query,
                    query_hash=query_hash,
                    fetched_at=item.fetched_at,
                    summary=redact_text(item.summary),
                    raw_ref=f"evidence:{job.investigation_id}:{item.source}",
                    raw=redacted,
                    truncated=item.truncated,
                    content_hash=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
                )
                session.add(evidence_row)
                stored_evidence.append(
                    {
                        "id": evidence_id,
                        "investigation_id": job.investigation_id,
                        "cluster_id": cluster.id,
                        "source": item.source,
                        "query": safe_query,
                        "fetched_at": item.fetched_at.isoformat(),
                        "summary": redact_text(item.summary),
                        "raw_ref": evidence_row.raw_ref,
                        "raw": redacted,
                        "truncated": item.truncated,
                        "content_hash": evidence_row.content_hash,
                    }
                )
            job.status = "completed"
            job.result = {
                "evidence": stored_evidence,
                "errors": [
                    {"tool": item.source, "error": redact_text(item.error)}
                    for item in body.errors
                ],
            }
            job.completed_at = now
            session.add(
                AuditLogRow(
                    ts=now,
                    actor=f"collector:{cluster.id}",
                    action="collector_result_accepted",
                    object_type="collector_job",
                    object_id=job.id,
                    details={"evidence_count": len(stored_evidence)},
                )
            )
            await session.commit()
        return {"status": "accepted"}

    return router


__all__ = ["create_collector_router"]
