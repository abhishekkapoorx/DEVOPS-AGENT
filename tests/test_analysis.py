import json

import pytest

from agent_server.investigations.analysis import analyze_context
from agent_server.investigations.evidence import ContextPack, Evidence
from agent_server.investigations.hypotheses import HypothesisResponse
from agent_server.investigations.llm import FakeLLMClient


def _pack():
    return ContextPack(
        investigation_id="i",
        alertname="KubeContainerOOMKilled",
        namespace="boutique",
        workload="recommendationservice",
        severity="critical",
        summary="memory pressure",
        evidence=[
            Evidence(
                id="ev-oom",
                investigation_id="i",
                source="kubernetes.pod_status",
                query="pod/recommendationservice",
                fetched_at="2026-11-15T09:00:00Z",
                summary="recommendationservice last terminated reason OOMKilled",
                raw_ref="evidence:i:pod",
            )
        ],
    )


@pytest.mark.asyncio
async def test_analysis_prompt_omits_large_non_log_raw_and_keeps_grounding_context():
    pack = _pack()
    pack.evidence[0].raw = {
        "pods": [
            {
                "pod_name": f"checkoutservice-{index:08d}",
                "phase": "Running",
                "ready": False,
                "restart_count": index,
            }
            for index in range(1_000)
        ]
    }
    client = FakeLLMClient([HypothesisResponse()])

    await analyze_context(pack, client)

    user_payload = json.loads(client.calls[0][1]["content"])
    evidence = user_payload["evidence"][0]
    assert len(client.calls[0][1]["content"]) < 5_000
    assert evidence["id"] == "ev-oom"
    assert evidence["summary"] == "recommendationservice last terminated reason OOMKilled"

    assert evidence["raw"] is None


@pytest.mark.asyncio
async def test_analysis_prompt_preserves_and_caps_log_evidence():
    pack = _pack()
    pack.evidence[0].source = "kubernetes.logs"
    pack.evidence[0].raw = {"current": "checkoutservice startup failure\n" * 1_000}
    client = FakeLLMClient([HypothesisResponse()])

    await analyze_context(pack, client)

    evidence = json.loads(client.calls[0][1]["content"])["evidence"][0]
    assert evidence["raw"]["truncated"] is True
    assert len(evidence["raw"]["preview"]) <= 4_096


@pytest.mark.asyncio
async def test_verifier_keeps_grounded_claim_and_drops_unknown_evidence():
    client = FakeLLMClient(
        [
            HypothesisResponse(
                hypotheses=[
                    {
                        "id": "h1",
                        "title": "Memory limit caused OOMKilled",
                        "root_cause_category": "resource",
                        "claims": [
                            {"text": "recommendationservice was OOMKilled", "evidence_ids": ["ev-oom"]},
                            {"text": "unsupported claim", "evidence_ids": ["missing"]},
                        ],
                    }
                ]
            )
        ]
    )

    outcome = await analyze_context(_pack(), client)

    assert outcome.verifier.claims_kept == 1
    assert outcome.verifier.claims_dropped == 1
    assert outcome.ranked[0][1].level in {"low", "medium", "high"}


@pytest.mark.asyncio
async def test_analysis_retries_once_when_all_model_claims_fail_grounding():
    client = FakeLLMClient(
        [
            HypothesisResponse(
                hypotheses=[
                    {
                        "id": "h1",
                        "title": "Unsupported root cause",
                        "root_cause_category": "unknown",
                        "claims": [
                            {
                                "text": "The database is down",
                                "evidence_ids": ["unknown-id"],
                            }
                        ],
                    }
                ]
            ),
            HypothesisResponse(
                hypotheses=[
                    {
                        "id": "h2",
                        "title": "Pod was OOMKilled",
                        "root_cause_category": "resource",
                        "claims": [
                            {
                                "text": "recommendationservice was OOMKilled",
                                "evidence_ids": ["ev-oom"],
                            }
                        ],
                    }
                ]
            ),
        ]
    )

    outcome = await analyze_context(_pack(), client)

    assert len(client.calls) == 2
    assert outcome.verifier.claims_kept == 1
    assert outcome.ranked[0][0].title == "Pod was OOMKilled"


@pytest.mark.asyncio
async def test_analysis_reports_verifier_result_from_retry_when_retry_is_still_ungrounded():
    client = FakeLLMClient(
        [
            HypothesisResponse(
                hypotheses=[
                    {
                        "id": "first",
                        "title": "First claim",
                        "root_cause_category": "unknown",
                        "claims": [{"text": "unsupported first claim", "evidence_ids": ["ev-oom"]}],
                    }
                ]
            ),
            HypothesisResponse(
                hypotheses=[
                    {
                        "id": "retry",
                        "title": "Retry claim",
                        "root_cause_category": "unknown",
                        "claims": [{"text": "unsupported retry claim", "evidence_ids": ["ev-oom"]}],
                    }
                ]
            ),
        ]
    )

    outcome = await analyze_context(_pack(), client)

    assert len(client.calls) == 2
    assert outcome.verifier.claims_kept == 0
    assert outcome.verifier.dropped[0]["hypothesis_id"] == "retry"
