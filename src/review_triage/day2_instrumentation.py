"""Small, append-only metric records for Day 2 paired baseline runs."""

from __future__ import annotations

from typing import Any

from review_triage.schemas import (
    Dimension,
    DimensionEvaluation,
    EvidenceProvenance,
    EvidenceStatus,
    FinalPolicyRoute,
    RouteDecision,
    TerminologyEvidenceState,
)


def build_day2_run_metrics(
    *,
    baseline_id: str,
    eval_run_id: str,
    case_id: str,
    route: RouteDecision,
    evaluations: list[DimensionEvaluation],
    evidence: TerminologyEvidenceState | None,
) -> dict[str, Any]:
    """Derive only fields already observable from a completed run.

    ``first_resolution_tool_call_index`` means first sufficient,
    non-conflicting system evidence, not post-Human correctness.  Correctness is
    deliberately left to the frozen metric calculation after Human GT join.
    """

    terminology = next(
        (item for item in evaluations if item.dimension == Dimension.TERMINOLOGY),
        None,
    )
    triggered = evidence is not None
    verdict: str | None = None
    first_resolution: int | None = None
    logical_tool_call_count = 0
    budget_exhausted = False
    trajectory: list[dict[str, Any]] = []
    memory_executed = False
    memory_admitted_used = False

    if evidence is not None:
        logical_tool_call_count = evidence.tool_call_count
        budget_exhausted = (
            evidence.tool_call_count >= evidence.max_tool_calls
            and evidence.evidence_status != EvidenceStatus.SUFFICIENT
        )
        memory_executed = "search_case_memory" in evidence.tools_called
        assessments_by_sequence = {
            index: assessment.model_dump(mode="json")
            for index, assessment in enumerate(evidence.assessments, start=1)
        }
        calls_by_action = {
            call.action_decision_id: call for call in evidence.tool_calls
        }
        for index, decision in enumerate(evidence.action_history, start=1):
            call = calls_by_action.get(decision.action_decision_id)
            trajectory.append(
                {
                    "sequence": index,
                    "action": decision.action.value,
                    "query": decision.query,
                    "result_state": call.result_status.value if call else None,
                    "assessor_state": assessments_by_sequence.get(index),
                    "stop_reason": evidence.stop_reason
                    if decision.action.value in {"STOP_SUFFICIENT", "ABSTAIN"}
                    else None,
                }
            )
        if evidence.evidence_status == EvidenceStatus.INSUFFICIENT:
            verdict = "INSUFFICIENT"
        elif evidence.evidence_status == EvidenceStatus.CONFLICT:
            verdict = "CONFLICT"
        elif evidence.evidence_status == EvidenceStatus.SUFFICIENT:
            first_resolution = evidence.tool_call_count
            # The post-evidence terminology judgment is the existing system
            # decision over admitted evidence: Neutral means the candidate is
            # accepted for the terminology claim; any issue rejects it.
            verdict = (
                "ACCEPTED"
                if terminology is not None and terminology.severity.value == "Neutral"
                else "REJECTED"
            )
            memory_admitted_used = any(
                item.provenance == EvidenceProvenance.CASE_MEMORY
                for item in evidence.verified_evidence
            )

    actual_human_review: bool | None
    if route.final_policy_route == FinalPolicyRoute.HUMAN_REQUIRED:
        actual_human_review = True
    elif route.final_policy_route == FinalPolicyRoute.AUTO_PASS:
        actual_human_review = False
    else:
        # NODE-06 sampling realization is not available until batch sampling.
        actual_human_review = None

    return {
        "baseline_id": baseline_id,
        "eval_run_id": eval_run_id,
        "case_id": case_id,
        "final_route": route.final_policy_route.value,
        "actual_human_review": actual_human_review,
        "logical_tool_call_count": logical_tool_call_count,
        "evidence_acquisition_triggered": triggered,
        "system_terminology_evidence_verdict": verdict,
        "first_resolution_tool_call_index": first_resolution,
        "budget_exhausted": budget_exhausted,
        "memory_search_executed": memory_executed,
        "validated_memory_admitted_used": memory_admitted_used,
        "trajectory": trajectory,
    }
