from __future__ import annotations

import unittest

from review_triage.persistence import SQLiteRepository
from review_triage.prompts import PROMPT_VERSION_BY_DIMENSION
from review_triage.evidence_tools import ControlledEvidenceTools
from review_triage.demo_evidence_pack_v1 import load_demo_evidence_pack_v1
from review_triage.normative_admission import DemoNormativeAdmissionV1
from review_triage.schemas import (
    Dimension,
    EvidenceAction,
    EvidenceCandidate,
    EvidenceProvenance,
    EvidenceStatus,
    FinalPolicyRoute,
    ProcessingStatus,
    Severity,
    VerificationRoute,
)
from review_triage.workflow import (
    Gate2Workflow,
    POST_EVAL_TERM_CANDIDATE_NOT_EXACT_SOURCE_SPAN,
    is_exact_source_span_v1,
)
from tests.helpers import (
    AcceptRelevantAssessor,
    FakeStructuredLLM,
    FeedbackDrivenSelector,
)


INPUT = {
    "source_text": "Continue",
    "translation": "继续",
    "content_type": "UI",
}


class WorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository = SQLiteRepository(":memory:")

    def tearDown(self) -> None:
        self.repository.close()

    def test_post_eval_exact_source_span_contract_accepts_literal_minimal_span(self) -> None:
        self.assertTrue(
            is_exact_source_span_v1(
                source_text="COOL TENCEL™. Refreshing...",
                term_candidate="TENCEL™",
            )
        )

    def test_post_eval_invalid_source_span_fails_closed_without_rewrite(self) -> None:
        invalid_candidate = (
            "COOL TENCEL™ (specifically the TENCEL™ brand component)"
        )
        source_text = "COOL TENCEL™. Refreshing..."
        self.assertFalse(
            is_exact_source_span_v1(
                source_text=source_text,
                term_candidate=invalid_candidate,
            )
        )
        llm = FakeStructuredLLM(
            terminology_requires_evidence=True,
            terminology_term_candidate=invalid_candidate,
        )

        result = Gate2Workflow(
            repository=self.repository,
            llm=llm,
            normative_admission_policy=DemoNormativeAdmissionV1(
                load_demo_evidence_pack_v1()
            ),
        ).run(
            eval_run_id="run-invalid-post-eval-source-span",
            raw_input={
                "source_text": source_text,
                "translation": "酷爽天丝™。清爽……",
                "content_type": "MARKETING",
                "brand_or_domain": "brooklinen.com",
            },
        )

        self.assertIsNone(result.processing_error)
        self.assertTrue(result.post_eval_control.terminology.requires_external_evidence)
        self.assertEqual(
            result.post_eval_control.terminology.term_candidate,
            invalid_candidate,
        )
        evidence = result.terminology_evidence
        self.assertEqual(evidence.term_candidate, invalid_candidate)
        self.assertEqual(evidence.evidence_status, EvidenceStatus.INSUFFICIENT)
        self.assertEqual(evidence.stop_action, EvidenceAction.ABSTAIN)
        self.assertEqual(
            evidence.stop_reason,
            POST_EVAL_TERM_CANDIDATE_NOT_EXACT_SOURCE_SPAN,
        )
        self.assertEqual(evidence.tool_call_count, 0)
        self.assertEqual(evidence.verified_evidence, [])
        self.assertEqual(evidence.normative_admission_decisions, [])
        self.assertEqual(
            result.route_decision.final_policy_route,
            FinalPolicyRoute.HUMAN_REQUIRED,
        )
        terminology_reliability = next(
            decision
            for decision in result.reliability_decisions
            if decision.dimension == Dimension.TERMINOLOGY
        )
        self.assertEqual(
            terminology_reliability.verification_route,
            VerificationRoute.HUMAN_VERIFY,
        )
        self.assertEqual(
            terminology_reliability.override_reason,
            "TERMINOLOGY_EVIDENCE_INSUFFICIENT",
        )
        node_03 = self.repository.fetch_all(
            "SELECT reason_code, tool_call_count, evidence_status, stop_reason "
            "FROM node_audit_logs WHERE node_name='NODE-03'"
        )[0]
        self.assertEqual(
            node_03["reason_code"],
            POST_EVAL_TERM_CANDIDATE_NOT_EXACT_SOURCE_SPAN,
        )
        self.assertEqual(node_03["tool_call_count"], 0)
        self.assertEqual(node_03["evidence_status"], "INSUFFICIENT")
        self.assertEqual(
            node_03["stop_reason"],
            POST_EVAL_TERM_CANDIDATE_NOT_EXACT_SOURCE_SPAN,
        )
        evidence_prompt_versions = {
            "node03_evidence_action_selector_v1",
            "node03_evidence_assessor_v1",
        }
        self.assertTrue(
            evidence_prompt_versions.isdisjoint(
                call["prompt_version"] for call in llm.calls
            )
        )

    def test_vertical_slice_auto_pass_and_audit_trace(self) -> None:
        llm = FakeStructuredLLM(risk_level="LOW")
        result = Gate2Workflow(repository=self.repository, llm=llm).run(
            eval_run_id="run-auto-pass",
            raw_input=INPUT,
        )
        self.assertIsNone(result.processing_error)
        self.assertEqual(
            result.route_decision.final_policy_route, FinalPolicyRoute.AUTO_PASS
        )
        node_names = [
            row["node_name"]
            for row in self.repository.fetch_all(
                "SELECT node_name FROM node_audit_logs ORDER BY audit_id"
            )
        ]
        self.assertEqual(
            node_names,
            [
                "NODE-00",
                "NODE-01",
                "NODE-02-TERMINOLOGY",
                "NODE-02-ACCURACY",
                "NODE-02-LOCALE",
                "NODE-02-AUDIENCE",
                "NODE-02-POST-EVAL-CONTROL",
                "NODE-04",
                "NODE-05",
            ],
        )
        quality_calls = [
            call
            for call in llm.calls
            if call["prompt"] is not None and hasattr(call["prompt"], "dimension")
        ]
        self.assertEqual(len(quality_calls), 4)
        for call in quality_calls:
            self.assertNotIn("risk_level", call["payload"])
            self.assertNotIn("case_risk", call["payload"])
            self.assertEqual(
                set(call["payload"]),
                {"source_text", "translation_text", "content_type"},
            )

    def test_major_routes_human_with_explainable_chain(self) -> None:
        llm = FakeStructuredLLM(
            risk_level="LOW",
            severities={Dimension.ACCURACY: Severity.MAJOR},
        )
        result = Gate2Workflow(repository=self.repository, llm=llm).run(
            eval_run_id="run-major",
            raw_input=INPUT,
        )
        self.assertEqual(
            result.route_decision.final_policy_route,
            FinalPolicyRoute.HUMAN_REQUIRED,
        )
        self.assertIn(
            "ACCURACY_BLOCKING_SEVERITY",
            result.route_decision.route_reason_codes,
        )
        route_log = self.repository.fetch_all(
            "SELECT reason_code, decision_reason FROM node_audit_logs "
            "WHERE node_name='NODE-05'"
        )[0]
        self.assertIn("ACCURACY_BLOCKING_SEVERITY", route_log["reason_code"])
        self.assertIn("Maximum Intervention Wins", route_log["decision_reason"])

    def test_trace_preserves_policy_route_and_blocking_reason(self) -> None:
        llm = FakeStructuredLLM(
            risk_level="HIGH",
            severities={Dimension.ACCURACY: Severity.MAJOR},
        )
        result = Gate2Workflow(repository=self.repository, llm=llm).run(
            eval_run_id="run-explainable-chain",
            raw_input=INPUT,
        )
        accuracy = next(
            item
            for item in result.reliability_decisions
            if item.dimension == Dimension.ACCURACY
        )
        self.assertEqual(accuracy.verification_route.value, "SAMPLE_AUDIT")
        self.assertEqual(result.route_decision.final_policy_route.value, "HUMAN_REQUIRED")
        self.assertIn("ACCURACY_SAMPLE_AUDIT", result.route_decision.route_reason_codes)
        self.assertIn(
            "ACCURACY_BLOCKING_SEVERITY",
            result.route_decision.route_reason_codes,
        )

    def test_terminology_evidence_miss_changes_action_and_persists_causal_trace(self) -> None:
        llm = FakeStructuredLLM(terminology_requires_evidence=True)
        class GlossaryFirstSelector(FeedbackDrivenSelector):
            def select_action(self, state):
                decision = super().select_action(state)
                if state.tool_call_count == 0:
                    return self._decision(
                        state,
                        decision.input_state,
                        EvidenceAction.SEARCH_GLOSSARY,
                        "Brand context makes glossary the first controlled source.",
                        state.term_candidate,
                    )
                return decision

        selector = GlossaryFirstSelector()
        official = EvidenceCandidate(
            term_candidate="Continue",
            provenance=EvidenceProvenance.OFFICIAL_DOCS,
            source_ref="official://acme/ui/continue",
            content="The designated zh-CN UI translation is 继续.",
            claim_key="continue",
            claim_value="继续",
            brand_or_domain="Acme",
            is_official_source=True,
            supports_normative_claim=True,
        )
        result = Gate2Workflow(
            repository=self.repository,
            llm=llm,
            evidence_selector=selector,
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(official_docs=[official]),
        ).run(
            eval_run_id="run-evidence-needed",
            raw_input={**INPUT, "brand_or_domain": "Acme"},
        )
        self.assertIsNone(result.processing_error)
        self.assertEqual(
            result.terminology_evidence.evidence_status, EvidenceStatus.SUFFICIENT
        )
        self.assertEqual(
            result.terminology_evidence.tools_called,
            ["search_glossary", "search_official_docs"],
        )
        action_rows = self.repository.fetch_all(
            "SELECT sequence_number, action, based_on_tool_call_count, input_state_json "
            "FROM evidence_action_decisions ORDER BY sequence_number"
        )
        self.assertEqual(
            [row["action"] for row in action_rows],
            ["SEARCH_GLOSSARY", "SEARCH_OFFICIAL_DOCS"],
        )
        self.assertEqual(action_rows[1]["based_on_tool_call_count"], 1)
        self.assertIn('"result_status": "MISS"', action_rows[1]["input_state_json"])
        trace = self.repository.fetch_evidence_trace(result.review_case.case_id)
        self.assertEqual(
            [row["action"] for row in trace],
            ["SEARCH_GLOSSARY", "SEARCH_OFFICIAL_DOCS"],
        )
        self.assertEqual(trace[0]["tool_result_status"], "MISS")
        self.assertEqual(trace[1]["tool_result_status"], "HIT")
        tool_row = self.repository.fetch_all(
            "SELECT action_decision_id, result_status FROM tool_calls "
            "ORDER BY sequence_number"
        )[0]
        first_action_id = self.repository.fetch_all(
            "SELECT action_decision_id FROM evidence_action_decisions "
            "WHERE sequence_number=1"
        )[0]["action_decision_id"]
        self.assertEqual(tool_row["action_decision_id"], first_action_id)
        self.assertEqual(tool_row["result_status"], "MISS")
        node_order = [
            row["node_name"]
            for row in self.repository.fetch_all(
                "SELECT node_name FROM node_audit_logs ORDER BY audit_id"
            )
        ]
        self.assertLess(node_order.index("NODE-03"), node_order.index("NODE-02-TERMINOLOGY-FINAL"))
        self.assertLess(node_order.index("NODE-02-TERMINOLOGY-FINAL"), node_order.index("NODE-04"))
        self.assertLess(node_order.index("NODE-04"), node_order.index("NODE-05"))
        final_calls = [
            call
            for call in llm.calls
            if call["prompt_version"] == "node02a_terminology_final_v1"
        ]
        self.assertEqual(len(final_calls), 1)
        self.assertIn("verified_evidence", final_calls[0]["payload"])
        self.assertNotIn("risk_level", final_calls[0]["payload"])

    def test_evidence_insufficient_is_overridden_to_human_required(self) -> None:
        llm = FakeStructuredLLM(
            risk_level="LOW", terminology_requires_evidence=True
        )
        result = Gate2Workflow(
            repository=self.repository,
            llm=llm,
            evidence_selector=FeedbackDrivenSelector(),
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(),
            max_tool_calls=1,
        ).run(
            eval_run_id="run-evidence-insufficient",
            raw_input={**INPUT, "brand_or_domain": "Acme"},
        )
        self.assertEqual(
            result.terminology_evidence.evidence_status,
            EvidenceStatus.INSUFFICIENT,
        )
        terminology_policy = next(
            item
            for item in result.reliability_decisions
            if item.dimension == Dimension.TERMINOLOGY
        )
        self.assertEqual(terminology_policy.verification_route.value, "HUMAN_VERIFY")
        self.assertEqual(
            terminology_policy.override_reason,
            "TERMINOLOGY_EVIDENCE_INSUFFICIENT",
        )
        self.assertEqual(
            result.route_decision.final_policy_route,
            FinalPolicyRoute.HUMAN_REQUIRED,
        )

    def test_needs_context_stops_before_quality_evaluation(self) -> None:
        llm = FakeStructuredLLM(insufficient_context=True)
        result = Gate2Workflow(repository=self.repository, llm=llm).run(
            eval_run_id="run-needs-context",
            raw_input=INPUT,
        )
        self.assertEqual(
            result.review_case.processing_status, ProcessingStatus.NEEDS_CONTEXT
        )
        self.assertIsNone(result.route_decision)
        count = self.repository.fetch_all(
            "SELECT COUNT(*) AS count FROM dimension_evaluations"
        )[0]["count"]
        self.assertEqual(count, 0)

    def test_out_of_scope_stops_before_llm(self) -> None:
        llm = FakeStructuredLLM()
        result = Gate2Workflow(repository=self.repository, llm=llm).run(
            eval_run_id="run-out-of-scope",
            raw_input={**INPUT, "content_type": "OTHER"},
        )
        self.assertEqual(
            result.review_case.processing_status, ProcessingStatus.OUT_OF_SCOPE
        )
        self.assertEqual(llm.calls, [])
        self.assertIsNone(result.route_decision)

    def test_invalid_input_has_frozen_status_name(self) -> None:
        llm = FakeStructuredLLM()
        result = Gate2Workflow(repository=self.repository, llm=llm).run(
            eval_run_id="run-invalid-input",
            raw_input={"source_text": "Continue", "content_type": "UI"},
        )
        self.assertEqual(result.processing_error.error_code, "INVALID_INPUT")
        self.assertEqual(result.processing_error.node_name, "NODE-00")
        self.assertEqual(llm.calls, [])

    def test_invalid_json_is_explicit_failure_never_auto_pass(self) -> None:
        llm = FakeStructuredLLM(
            invalid_prompt=PROMPT_VERSION_BY_DIMENSION[Dimension.ACCURACY]
        )
        result = Gate2Workflow(repository=self.repository, llm=llm).run(
            eval_run_id="run-invalid-json",
            raw_input=INPUT,
        )
        self.assertIsNotNone(result.processing_error)
        self.assertEqual(result.processing_error.error_code, "LLM_INVALID_JSON")
        self.assertIsNone(result.route_decision)
        route_count = self.repository.fetch_all(
            "SELECT COUNT(*) AS count FROM routing_decisions"
        )[0]["count"]
        self.assertEqual(route_count, 0)
        case = self.repository.fetch_all(
            "SELECT processing_status FROM review_cases"
        )[0]
        self.assertEqual(case["processing_status"], "PROCESSING_ERROR")

    def test_api_failure_is_explicit_failure_never_auto_pass(self) -> None:
        class BrokenLLM(FakeStructuredLLM):
            def invoke_structured(self, **kwargs):
                raise ConnectionError("provider unavailable")

        result = Gate2Workflow(
            repository=self.repository, llm=BrokenLLM()
        ).run(eval_run_id="run-api-error", raw_input=INPUT)
        self.assertEqual(result.processing_error.error_code, "LLM_API_FAILURE")
        self.assertIsNone(result.route_decision)

    def test_schema_mismatch_is_explicit_failure_never_auto_pass(self) -> None:
        class BadSchemaLLM(FakeStructuredLLM):
            def invoke_structured(self, **kwargs):
                if kwargs["prompt_version"] in {
                    "node01_risk_classifier_v1",
                    "node01_risk_classifier_v2",
                    "node01_risk_classifier_v3",
                }:
                    return {"risk_level": "LOW", "reason": "ok", "unexpected": True}
                return super().invoke_structured(**kwargs)

        result = Gate2Workflow(
            repository=self.repository, llm=BadSchemaLLM()
        ).run(eval_run_id="run-schema-error", raw_input=INPUT)
        self.assertEqual(result.processing_error.error_code, "LLM_SCHEMA_MISMATCH")
        self.assertIsNone(result.route_decision)


if __name__ == "__main__":
    unittest.main()
