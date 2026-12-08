from __future__ import annotations

import unittest

from review_triage.evidence import action_input_state
from review_triage.evidence_tools import ControlledEvidenceTools
from review_triage.persistence import SQLiteRepository
from review_triage.sampling import node_06_sample_batch
from review_triage.schemas import (
    Dimension,
    EvidenceAction,
    EvidenceCandidate,
    EvidenceProvenance,
    EvidenceStatus,
    FinalPolicyRoute,
    HumanDisposition,
    HumanReviewSubmission,
    MemoryWriteStatus,
    ReviewMode,
    RouteDecision,
    Severity,
)
from review_triage.service import ReviewTriageService
from review_triage.workflow import ReviewTriageWorkflow
from tests.helpers import (
    AcceptRelevantAssessor,
    FakeStructuredLLM,
    FeedbackDrivenSelector,
)


INPUT = {
    "source_text": "Continue",
    "translation": "继续",
    "content_type": "UI",
    "brand_or_domain": "Acme",
}


def official_candidate(
    *,
    provenance: EvidenceProvenance = EvidenceProvenance.OFFICIAL_DOCS,
    claim_value: str = "继续",
) -> EvidenceCandidate:
    return EvidenceCandidate(
        term_candidate="Continue",
        provenance=provenance,
        source_ref=f"{provenance.value.casefold()}://acme/continue/{claim_value}",
        content=f"The designated zh-CN translation is {claim_value}.",
        claim_key="continue",
        claim_value=claim_value,
        brand_or_domain="Acme",
        is_official_source=True,
        supports_normative_claim=True,
    )


def sample_route(case_id: str) -> RouteDecision:
    return RouteDecision(
        case_id=case_id,
        final_policy_route=FinalPolicyRoute.SAMPLE_POOL,
        triggering_dimensions=[Dimension.LOCALE],
        blocking_dimensions=[],
        sample_audit_dimensions=[Dimension.LOCALE],
        route_reason_codes=["LOCALE_SAMPLE_AUDIT"],
    )


class GlossaryFirstSelector(FeedbackDrivenSelector):
    def select_action(self, state):
        decision = super().select_action(state)
        if state.tool_call_count == 0:
            return self._decision(
                state,
                decision.input_state,
                EvidenceAction.SEARCH_GLOSSARY,
                "Brand context selects the glossary first.",
                state.term_candidate,
            )
        return decision


class ConflictSelector(FeedbackDrivenSelector):
    def select_action(self, state):
        snapshot = action_input_state(state)
        if state.tool_call_count == 0:
            return self._decision(
                state,
                snapshot,
                EvidenceAction.SEARCH_MEMORY,
                "Retrieve the approved historical claim.",
                state.term_candidate,
            )
        return self._decision(
            state,
            snapshot,
            EvidenceAction.SEARCH_OFFICIAL_DOCS,
            "Cross-check against the controlled official KB.",
            state.term_candidate,
        )


class Day1SmokeTests(unittest.TestCase):
    """The sixteen frozen Day 1 smoke scenarios, one test per scenario."""

    def setUp(self) -> None:
        self.repository = SQLiteRepository(":memory:")

    def tearDown(self) -> None:
        self.repository.close()

    def run_case(self, run_id: str, llm: FakeStructuredLLM, **workflow_kwargs):
        workflow = ReviewTriageWorkflow(
            repository=self.repository, llm=llm, **workflow_kwargs
        )
        return workflow.run(eval_run_id=run_id, raw_input=INPUT)

    def test_01_normal_non_blocking_auto_pass(self) -> None:
        result = self.run_case("smoke-01", FakeStructuredLLM(risk_level="LOW"))
        self.assertEqual(
            result.route_decision.final_policy_route, FinalPolicyRoute.AUTO_PASS
        )

    def test_02_sample_pool(self) -> None:
        result = self.run_case("smoke-02", FakeStructuredLLM(risk_level="MEDIUM"))
        self.assertEqual(
            result.route_decision.final_policy_route, FinalPolicyRoute.SAMPLE_POOL
        )

    def test_03_human_required_due_to_human_verify(self) -> None:
        result = self.run_case("smoke-03", FakeStructuredLLM(risk_level="HIGH"))
        self.assertEqual(
            result.route_decision.final_policy_route,
            FinalPolicyRoute.HUMAN_REQUIRED,
        )
        self.assertIn(
            "TERMINOLOGY_HUMAN_VERIFY",
            result.route_decision.route_reason_codes,
        )

    def test_04_human_required_due_to_major_or_critical(self) -> None:
        result = self.run_case(
            "smoke-04",
            FakeStructuredLLM(
                risk_level="LOW",
                severities={Dimension.ACCURACY: Severity.CRITICAL},
            ),
        )
        self.assertEqual(
            result.route_decision.final_policy_route,
            FinalPolicyRoute.HUMAN_REQUIRED,
        )
        self.assertIn(
            "ACCURACY_BLOCKING_SEVERITY",
            result.route_decision.route_reason_codes,
        )

    def test_05_terminology_triggers_evidence_loop(self) -> None:
        result = self.run_case(
            "smoke-05",
            FakeStructuredLLM(terminology_requires_evidence=True),
            evidence_selector=FeedbackDrivenSelector(),
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(
                official_docs=[official_candidate()]
            ),
        )
        self.assertIsNotNone(result.terminology_evidence)
        node_names = [
            row["node_name"]
            for row in self.repository.fetch_all(
                "SELECT node_name FROM node_audit_logs ORDER BY audit_id"
            )
        ]
        self.assertIn("NODE-03", node_names)

    def test_06_tool_hit_sufficient_stop(self) -> None:
        result = self.run_case(
            "smoke-06",
            FakeStructuredLLM(terminology_requires_evidence=True),
            evidence_selector=FeedbackDrivenSelector(),
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(
                official_docs=[official_candidate()]
            ),
        )
        evidence = result.terminology_evidence
        self.assertEqual(evidence.evidence_status, EvidenceStatus.SUFFICIENT)
        self.assertEqual(evidence.stop_action, EvidenceAction.STOP_SUFFICIENT)
        self.assertEqual(evidence.tool_call_count, 1)

    def test_07_tool_miss_changes_next_tool(self) -> None:
        result = self.run_case(
            "smoke-07",
            FakeStructuredLLM(terminology_requires_evidence=True),
            evidence_selector=GlossaryFirstSelector(),
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(
                official_docs=[official_candidate()]
            ),
        )
        evidence = result.terminology_evidence
        self.assertEqual(
            evidence.tools_called, ["search_glossary", "search_official_docs"]
        )
        self.assertEqual(evidence.tool_calls[0].result_status.value, "MISS")
        self.assertEqual(
            evidence.action_history[1].input_state["previous_tool_results"][-1][
                "result_status"
            ],
            "MISS",
        )

    def test_08_evidence_conflict_abstain_human(self) -> None:
        result = self.run_case(
            "smoke-08",
            FakeStructuredLLM(risk_level="LOW", terminology_requires_evidence=True),
            evidence_selector=ConflictSelector(),
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(
                case_memory=[
                    EvidenceCandidate(
                        term_candidate="Continue",
                        provenance=EvidenceProvenance.CASE_MEMORY,
                        source_ref="memory://acme/continue",
                        content="Continue was previously translated as 继续.",
                        claim_key="continue",
                        claim_value="继续",
                        brand_or_domain="Acme",
                        validation_status="HUMAN_VALIDATED",
                    )
                ],
                official_docs=[official_candidate(claim_value="持续")],
            ),
        )
        self.assertEqual(
            result.terminology_evidence.evidence_status, EvidenceStatus.CONFLICT
        )
        self.assertEqual(
            result.route_decision.final_policy_route,
            FinalPolicyRoute.HUMAN_REQUIRED,
        )

    def test_09_tool_budget_reached_abstain(self) -> None:
        result = self.run_case(
            "smoke-09",
            FakeStructuredLLM(risk_level="LOW", terminology_requires_evidence=True),
            evidence_selector=GlossaryFirstSelector(),
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(),
            max_tool_calls=1,
        )
        evidence = result.terminology_evidence
        self.assertEqual(evidence.evidence_status, EvidenceStatus.INSUFFICIENT)
        self.assertEqual(evidence.stop_reason, "TOOL_BUDGET_REACHED")
        self.assertEqual(evidence.tool_call_count, 1)
        self.assertEqual(
            result.route_decision.final_policy_route,
            FinalPolicyRoute.HUMAN_REQUIRED,
        )

    def test_10_needs_context(self) -> None:
        result = self.run_case(
            "smoke-10", FakeStructuredLLM(insufficient_context=True)
        )
        self.assertEqual(result.review_case.processing_status.value, "NEEDS_CONTEXT")
        self.assertIsNone(result.route_decision)

    def test_11_out_of_scope(self) -> None:
        workflow = ReviewTriageWorkflow(
            repository=self.repository, llm=FakeStructuredLLM()
        )
        result = workflow.run(
            eval_run_id="smoke-11",
            raw_input={**INPUT, "content_type": "OTHER"},
        )
        self.assertEqual(result.review_case.processing_status.value, "OUT_OF_SCOPE")
        self.assertIsNone(result.risk_result)

    def test_12_sample_pool_deterministic_selection(self) -> None:
        decisions = [sample_route(f"case-{index:02d}") for index in range(11)]
        first = node_06_sample_batch(
            eval_run_id="smoke-12", route_decisions=decisions
        )
        second = node_06_sample_batch(
            eval_run_id="smoke-12", route_decisions=list(reversed(decisions))
        )
        self.assertEqual(first.selected_case_ids, second.selected_case_ids)
        self.assertEqual(first.sample_size, 2)

    def _human_memory_closure(
        self,
        run_id: str,
        *,
        disposition: HumanDisposition,
        frozen: bool,
    ):
        service = ReviewTriageService(
            workflow=ReviewTriageWorkflow(
                repository=self.repository,
                llm=FakeStructuredLLM(risk_level="HIGH"),
            ),
            repository=self.repository,
        )
        automated = service.process_case(eval_run_id=run_id, raw_input=INPUT)
        return service.complete_human_case(
            automated=automated,
            submission=HumanReviewSubmission(
                review_mode=ReviewMode.OPERATIONAL_ASSISTED,
                human_terminology_severity=Severity.NEUTRAL,
                human_accuracy_severity=Severity.NEUTRAL,
                human_locale_severity=Severity.NEUTRAL,
                human_audience_severity=Severity.NEUTRAL,
                human_final_disposition=disposition,
                human_notes="Four-dimensional Human review completed.",
                reviewer_id="smoke-reviewer",
            ),
            memory_write_allowed=not frozen,
            is_frozen_holdout=frozen,
            memory_snapshot_id="memory_snapshot_v1",
        )

    def test_13_human_review_eligible_memory_write(self) -> None:
        closure = self._human_memory_closure(
            "smoke-13",
            disposition=HumanDisposition.APPROVE_AS_IS,
            frozen=False,
        )
        self.assertEqual(
            closure.memory_write.memory_write_status, MemoryWriteStatus.WRITTEN
        )

    def test_14_unresolved_memory_rejected(self) -> None:
        closure = self._human_memory_closure(
            "smoke-14",
            disposition=HumanDisposition.UNRESOLVED,
            frozen=False,
        )
        self.assertEqual(
            closure.memory_write.memory_write_status,
            MemoryWriteStatus.SKIPPED_NOT_ELIGIBLE,
        )
        self.assertEqual(
            self.repository.fetch_all("SELECT COUNT(*) count FROM case_memory")[0][
                "count"
            ],
            0,
        )

    def test_15_frozen_eval_memory_write_blocked(self) -> None:
        closure = self._human_memory_closure(
            "smoke-15",
            disposition=HumanDisposition.APPROVE_AS_IS,
            frozen=True,
        )
        self.assertEqual(
            closure.memory_write.memory_write_status,
            MemoryWriteStatus.BLOCKED_EVAL_FREEZE,
        )

    def test_16_llm_api_error_explicit_safe_failure_never_auto_pass(self) -> None:
        class BrokenLLM(FakeStructuredLLM):
            def invoke_structured(self, **kwargs):
                raise ConnectionError("provider unavailable")

        workflow = ReviewTriageWorkflow(repository=self.repository, llm=BrokenLLM())
        result = workflow.run(eval_run_id="smoke-16", raw_input=INPUT)
        self.assertEqual(result.processing_error.error_code, "LLM_API_FAILURE")
        self.assertEqual(result.processing_error.safe_disposition, "STOP_PROCESSING")
        self.assertIsNone(result.route_decision)
        self.assertEqual(
            self.repository.fetch_all(
                "SELECT COUNT(*) count FROM routing_decisions"
            )[0]["count"],
            0,
        )


if __name__ == "__main__":
    unittest.main()
