from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from review_triage.day2_baselines import (
    A_PROMPT_VERSION,
    FixedEvidenceActionSelector,
    FixedWorkflowBaselineRunner,
    LLMOnlyBaselineRunner,
    build_fixed_evidence_query_plan,
    build_comparative_c_workflow,
    build_shared_pre_evidence_workflow,
    load_frozen_available_evidence_actions,
    load_comparative_runtime_config,
    load_shared_evidence_tools,
)
from review_triage.evidence import TerminologyEvidenceLoop
from review_triage.evidence_tools import ControlledEvidenceTools
from review_triage.persistence import SQLiteRepository
from review_triage.schemas import (
    EvidenceAction,
    EvidenceActionDecision,
    EvidenceCandidate,
    EvidenceProvenance,
    EvidenceStatus,
    FinalPolicyRoute,
    TerminologyEvidenceState,
)
from review_triage.workflow import ReviewTriageWorkflow
from tests.helpers import AcceptRelevantAssessor, FakeStructuredLLM


INPUT = {
    "source_text": "Continue",
    "translation": "继续",
    "content_type": "UI",
    "brand_or_domain": "Acme",
}

INPUT_WITHOUT_SNAPSHOT_TERMS = {
    **INPUT,
    "source_text": "unmatched-source-zz",
    "translation": "unmatched-translation-zz",
}


def a_output(*, requires_evidence: bool = False) -> dict[str, Any]:
    return {
        "case_risk": {"risk_level": "LOW", "risk_factors": [], "reason": "Low test risk."},
        "terminology": {
            "severity": "Neutral", "q1": "No visible terminology issue.", "q2": "No issue.",
            "notes": "Test terminology judgment.", "model_reported_sources": [], "term_type": "UI label",
            "requires_external_evidence": requires_evidence,
            "term_candidate": "Continue" if requires_evidence else None,
            "evidence_need": "official UI term" if requires_evidence else None,
            "normative_claim": requires_evidence,
        },
        "accuracy": {"severity": "Neutral", "q1": "Accurate.", "q2": "No issue.", "notes": "Test accuracy judgment.", "unresolved_external_support": False},
        "locale": {"severity": "Neutral", "q1": "Localized.", "q2": "No issue.", "notes": "Test locale judgment.", "unresolved_external_support": False},
        "audience": {"severity": "Neutral", "q1": "Appropriate.", "q2": "No issue.", "notes": "Test audience judgment.", "unresolved_external_support": False},
    }


class AOnlyLLM:
    model_version = "test-a-model"

    def __init__(self, *, output: dict[str, Any] | None = None, fail: bool = False) -> None:
        self.output = output or a_output()
        self.fail = fail
        self.calls: list[str] = []

    def invoke_structured(self, *, prompt_version: str, payload: Mapping[str, Any], output_schema: type[BaseModel], prompt=None):
        self.calls.append(prompt_version)
        if self.fail:
            raise RuntimeError("synthetic provider failure")
        if prompt_version != A_PROMPT_VERSION:
            raise AssertionError("A must issue one A-only prompt")
        return self.output


class OfficialThenRewriteSelector:
    """Synthetic C selector: rewrites an official-only query after a MISS."""

    model_version = "synthetic-c-selector-v1"
    prompt_version = "synthetic-c-selector-v1"

    def select_action(self, state: TerminologyEvidenceState) -> EvidenceActionDecision:
        if not state.tool_calls:
            query, reason = "unmatchedzzzz", "First official query misses."
        elif state.tool_call_count == 1:
            query, reason = "resolved synthetic term", "MISS changes the next official query."
        else:
            return EvidenceActionDecision(
                action=EvidenceAction.STOP_SUFFICIENT,
                reason="Verified official evidence is present.",
                query=None,
                based_on_tool_call_count=state.tool_call_count,
                input_state={}, model_version=self.model_version, prompt_version=self.prompt_version,
            )
        return EvidenceActionDecision(
            action=EvidenceAction.SEARCH_OFFICIAL_DOCS,
            reason=reason, query=query,
            based_on_tool_call_count=state.tool_call_count,
            input_state={}, model_version=self.model_version, prompt_version=self.prompt_version,
        )


class Day2BaselineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository = SQLiteRepository(":memory:")

    def tearDown(self) -> None:
        self.repository.close()

    def test_a_uses_exactly_one_call_and_no_tool(self) -> None:
        llm = AOnlyLLM()
        result = LLMOnlyBaselineRunner(repository=self.repository, llm=llm).run(
            eval_run_id="a-one-call", raw_input=INPUT
        )
        self.assertEqual(llm.calls, [A_PROMPT_VERSION])
        self.assertIsNone(result.terminology_evidence)
        self.assertEqual(result.route_decision.final_policy_route, FinalPolicyRoute.AUTO_PASS)
        metric = self.repository.fetch_all("SELECT * FROM day2_run_metrics")[0]
        self.assertEqual(metric["logical_tool_call_count"], 0)
        self.assertEqual(metric["evidence_acquisition_triggered"], 0)

    def test_frozen_runtime_config_and_shared_snapshot_are_hash_checked(self) -> None:
        config = load_comparative_runtime_config()
        tools = load_shared_evidence_tools()
        self.assertEqual(config["model"], "deepseek-v4-flash")
        self.assertEqual(tools.search_official_docs("paypal.com payment").status.value, "HIT")
        self.assertEqual(tools.search_glossary("payment").status.value, "MISS")
        self.assertEqual(load_frozen_available_evidence_actions(), (EvidenceAction.SEARCH_OFFICIAL_DOCS,))

    def test_a_external_support_and_failure_fail_closed(self) -> None:
        evidence_result = LLMOnlyBaselineRunner(
            repository=self.repository, llm=AOnlyLLM(output=a_output(requires_evidence=True))
        ).run(eval_run_id="a-evidence", raw_input=INPUT)
        self.assertEqual(evidence_result.terminology_evidence.evidence_status, EvidenceStatus.INSUFFICIENT)
        self.assertEqual(evidence_result.route_decision.final_policy_route, FinalPolicyRoute.HUMAN_REQUIRED)
        failure_result = LLMOnlyBaselineRunner(
            repository=self.repository, llm=AOnlyLLM(fail=True)
        ).run(eval_run_id="a-failure", raw_input=INPUT)
        self.assertEqual(failure_result.route_decision.final_policy_route, FinalPolicyRoute.HUMAN_REQUIRED)
        self.assertIn("A_TECHNICAL_FAILURE_FAIL_CLOSED", failure_result.route_decision.route_reason_codes)

    def test_b_query_plan_is_precomputed_and_does_not_rewrite(self) -> None:
        state = TerminologyEvidenceState(
            case_id="b-plan", term_candidate="Continue", evidence_need="official UI term",
            normative_claim=True, brand_or_domain="Acme", target_locale="zh-CN",
            translation_text="继续",
        )
        first = build_fixed_evidence_query_plan(state)
        selector = FixedEvidenceActionSelector()
        d1 = selector.select_action(state)
        state.available_actions = [EvidenceAction.SEARCH_OFFICIAL_DOCS]
        state.tool_call_count = 1
        state.tools_called.append("search_official_docs")
        d2 = selector.select_action(state)
        self.assertEqual(d1.action, EvidenceAction.SEARCH_OFFICIAL_DOCS)
        self.assertEqual(d1.query, first.official_q1)
        self.assertEqual(d2.action, EvidenceAction.SEARCH_OFFICIAL_DOCS)
        self.assertEqual(d2.query, first.official_q2)
        self.assertEqual(d2.input_state["precomputed_query_plan"]["official_q2"], first.official_q2)

    def test_b_fixed_sequence_budget_and_auditable_metrics(self) -> None:
        result = FixedWorkflowBaselineRunner(
            repository=self.repository,
            llm=FakeStructuredLLM(terminology_requires_evidence=True, terminology_term_candidate="unmatched-synthetic-term"),
        ).run(eval_run_id="b-empty-snapshot", raw_input=INPUT_WITHOUT_SNAPSHOT_TERMS)
        evidence = result.terminology_evidence
        self.assertEqual(evidence.tool_call_count, 2)
        self.assertEqual([item.action.value for item in evidence.action_history], [
            "SEARCH_OFFICIAL_DOCS", "SEARCH_OFFICIAL_DOCS", "ABSTAIN",
        ])
        self.assertEqual(result.route_decision.final_policy_route, FinalPolicyRoute.HUMAN_REQUIRED)
        metric = self.repository.fetch_all("SELECT * FROM day2_run_metrics")[0]
        self.assertEqual(metric["baseline_id"], "B_FIXED")
        self.assertEqual(metric["logical_tool_call_count"], 2)
        self.assertEqual(metric["system_terminology_evidence_verdict"], "INSUFFICIENT")
        self.assertEqual(metric["budget_exhausted"], 0)
        self.assertNotIn("SEARCH_MEMORY", metric["trajectory_json"])

    def test_c_can_adapt_within_the_official_only_action_space(self) -> None:
        official = EvidenceCandidate(
            term_candidate="resolved synthetic term", provenance=EvidenceProvenance.OFFICIAL_DOCS,
            source_ref="official://synthetic/resolved", content="resolved synthetic term",
            claim_key="resolved", claim_value="document", brand_or_domain="Acme",
            is_official_source=True, supports_normative_claim=True,
        )
        workflow = ReviewTriageWorkflow(
            repository=self.repository,
            llm=FakeStructuredLLM(terminology_requires_evidence=True),
            evidence_selector=OfficialThenRewriteSelector(),
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(official_docs=[official]),
            max_tool_calls=4,
            available_evidence_actions=(EvidenceAction.SEARCH_OFFICIAL_DOCS,),
            baseline_id="C_AGENT",
        )
        result = workflow.run(eval_run_id="c-adaptive-synthetic", raw_input=INPUT)
        evidence = result.terminology_evidence
        self.assertEqual(evidence.tool_call_count, 2)
        self.assertEqual([call.result_status.value for call in evidence.tool_calls], ["MISS", "HIT"])
        self.assertEqual(evidence.evidence_status, EvidenceStatus.SUFFICIENT)
        factory_workflow = build_comparative_c_workflow(repository=self.repository, llm=FakeStructuredLLM())
        self.assertEqual(factory_workflow.available_evidence_actions, (EvidenceAction.SEARCH_OFFICIAL_DOCS,))
        self.assertEqual(factory_workflow.max_tool_calls, 4)

    def test_b_and_c_can_import_the_identical_shared_pre_evidence_state(self) -> None:
        llm = FakeStructuredLLM(terminology_requires_evidence=False)
        shared = build_shared_pre_evidence_workflow(repository=self.repository, llm=llm)
        state = shared.prepare_shared_pre_evidence(
            eval_run_id="shared-pre", raw_input=INPUT, run_mode="SYNTHETIC"
        )
        b = FixedWorkflowBaselineRunner(repository=self.repository, llm=llm)
        c = build_comparative_c_workflow(repository=self.repository, llm=llm)
        b_result = b.run_from_shared_pre_evidence(
            eval_run_id="shared-b", shared=state, run_mode="SYNTHETIC"
        )
        c_result = c.run_from_shared_pre_evidence(
            eval_run_id="shared-c", shared=state, run_mode="SYNTHETIC"
        )
        self.assertEqual(b_result.risk_result.risk_level, c_result.risk_result.risk_level)
        self.assertEqual(
            [item.model_dump(mode="json", exclude={"case_id"}) for item in b_result.dimension_evaluations],
            [item.model_dump(mode="json", exclude={"case_id"}) for item in c_result.dimension_evaluations],
        )
        self.assertEqual(len(state.state_hash), 64)

    def test_b_stops_early_after_sufficient_evidence(self) -> None:
        official = EvidenceCandidate(
            term_candidate="Continue", provenance=EvidenceProvenance.OFFICIAL_DOCS,
            source_ref="official://acme/continue", content="Continue is 继续.",
            claim_key="continue", claim_value="继续", brand_or_domain="Acme",
            is_official_source=True, supports_normative_claim=True,
        )
        result = ReviewTriageWorkflow(
            repository=self.repository,
            llm=FakeStructuredLLM(terminology_requires_evidence=True),
            evidence_selector=FixedEvidenceActionSelector(),
            evidence_assessor=AcceptRelevantAssessor(),
            evidence_tools=ControlledEvidenceTools(official_docs=[official]),
            max_tool_calls=4,
            baseline_id="B_FIXED",
        ).run(eval_run_id="b-early-stop", raw_input=INPUT)
        self.assertEqual(result.terminology_evidence.evidence_status, EvidenceStatus.SUFFICIENT)
        self.assertEqual(result.terminology_evidence.tool_call_count, 1)
        self.assertEqual(result.terminology_evidence.stop_action, EvidenceAction.STOP_SUFFICIENT)
        self.assertEqual(
            [item.action for item in result.terminology_evidence.action_history],
            [EvidenceAction.SEARCH_OFFICIAL_DOCS],
        )
        metric = self.repository.fetch_all("SELECT * FROM day2_run_metrics")[0]
        self.assertEqual(metric["first_resolution_tool_call_index"], 1)
        self.assertEqual(metric["system_terminology_evidence_verdict"], "ACCEPTED")
