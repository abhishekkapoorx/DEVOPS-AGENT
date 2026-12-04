"""Bounded LLM hypothesis loop followed by deterministic verification."""

from __future__ import annotations

import json
from dataclasses import dataclass

from agent_server.investigations.confidence import Confidence, rank_hypotheses
from agent_server.investigations.evidence import ContextPack, Evidence
from agent_server.investigations.hypotheses import HypothesisResponse, VerifierReport, verify_hypotheses
from agent_server.investigations.llm import LLMClient, LLMBudget, LLMResult, prompt_hash
from agent_server.investigations.redaction import canonical_redacted_json, redact

_MAX_MODEL_LOG_CHARS = 4_096


@dataclass(frozen=True)
class AnalysisOutcome:
    response: HypothesisResponse
    verifier: VerifierReport
    ranked: list[tuple[object, Confidence]]
    llm_result: LLMResult
    prompt_hash: str


def _messages(pack: ContextPack) -> list[dict[str, str]]:
    evidence = [
        {
            "id": item.id,
            "source": item.source,
            "summary": item.summary,
            "raw": _model_raw(item),
        }
        for item in pack.evidence
    ]
    return [
        {
            "role": "system",
            "content": (
                "You are a read-only incident investigator. Produce only grounded hypotheses. "
                "Every claim must cite one or more evidence IDs. Suggested checks must be read-only. "
                "Do not invent evidence or claim remediation was performed. "
                "Return at most three hypotheses with concise claims and checks. Give each "
                "hypothesis a readable, plain-language explanation that distinguishes the "
                "supported observation from the possible interpretation, using only "
                "observations in its cited claims. Populate the explanation field with that "
                "concise explanation. For every claim, include "
                "one or two short, exact evidence quotes in evidence_quotes, each paired with "
                "its cited evidence ID. Make claims extractive: use concrete names, states, "
                "counts, or messages stated in the cited evidence. Avoid causal explanations "
                "or qualifiers not stated in that evidence. Populate possible_solutions with "
                "clear, natural-language options for each hypothesis. Keep every solution "
                "conditional on the hypothesis being confirmed, directly address a supported "
                "detail, and include a sensible validation or safety check. Do not invent "
                "configuration values, claim any action was performed, or recommend an "
                "unverified change as certain."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                redact(
                    {
                        "alert": pack.model_dump(exclude={"evidence"}),
                        "evidence": evidence,
                    }
                ),
                sort_keys=True,
            ),
        },
    ]


def _model_raw(item: Evidence) -> object:
    if item.source != "kubernetes.logs" or item.raw is None:
        return None
    raw_json = canonical_redacted_json(item.raw)
    if len(raw_json) <= _MAX_MODEL_LOG_CHARS:
        return json.loads(raw_json)
    return {"truncated": True, "preview": raw_json[:_MAX_MODEL_LOG_CHARS]}


async def analyze_context(
    pack: ContextPack,
    client: LLMClient,
    *,
    budget: LLMBudget | None = None,
) -> AnalysisOutcome:
    messages = _messages(pack)
    analysis_messages = messages
    result = await client.complete(messages, schema=HypothesisResponse, budget=budget)
    response = result.parsed
    if not isinstance(response, HypothesisResponse):
        try:
            response = HypothesisResponse.model_validate(response)
        except Exception:
            repair_messages = messages + [
                {
                    "role": "user",
                    "content": "Repair the previous response. Return only the required structured hypothesis schema.",
                }
            ]
            result = await client.complete(repair_messages, schema=HypothesisResponse, budget=budget)
            response = result.parsed
            if not isinstance(response, HypothesisResponse):
                response = HypothesisResponse.model_validate(response)
    verified, verifier = verify_hypotheses(response, pack.evidence)
    if verifier.claims_total and verifier.claims_kept == 0 and pack.evidence:
        evidence_ids = ", ".join(item.id for item in pack.evidence)
        retry_messages = messages + [
            {
                "role": "user",
                "content": (
                    "Your previous claims failed evidence verification. Try once more. "
                    "Use only facts directly stated in the evidence and cite the exact "
                    f"evidence IDs from this list: {evidence_ids}. Omit unsupported claims."
                ),
            }
        ]
        retry_result = await client.complete(
            retry_messages, schema=HypothesisResponse, budget=budget
        )
        retry_response = retry_result.parsed
        if not isinstance(retry_response, HypothesisResponse):
            retry_response = HypothesisResponse.model_validate(retry_response)
        retry_verified, retry_verifier = verify_hypotheses(
            retry_response, pack.evidence
        )
        result = retry_result
        analysis_messages = retry_messages
        verified, verifier = retry_verified, retry_verifier
    drop_ratio = verifier.claims_dropped / verifier.claims_total if verifier.claims_total else 0
    ranked = rank_hypotheses(verified.hypotheses, pack.evidence, pack.collection_errors, drop_ratio)
    return AnalysisOutcome(
        verified, verifier, ranked, result, prompt_hash(analysis_messages)
    )


__all__ = ["AnalysisOutcome", "analyze_context"]
