from __future__ import annotations

import unittest

from pydantic import ValidationError

from review_triage.schemas import (
    AccuracyDetails,
    ContentType,
    Dimension,
    DimensionEvaluation,
    EvidenceStatus,
    EvidenceAction,
    EvidenceProvenance,
    FinalPolicyRoute,
    HumanDisposition,
    HumanReviewResult,
    MemoryWriteResult,
    MemoryWriteStatus,
    PostEvalControlReviewCaseInput,
    ReliabilityDecision,
    ReviewCase,
    ReviewCaseInput,
    ReviewMode,
    RiskLevel,
    RiskResult,
    RouteDecision,
    SamplingDecision,
    Severity,
    SeverityCoverage,
    TerminologyEvidenceState,
    TerminologyControlDecision,
    VerifiedEvidence,
    VerificationRoute,
)


class SchemaTests(unittest.TestCase):
    def test_post_eval_control_external_contract_shape_is_unchanged(self) -> None:
        self.assertEqual(
            set(PostEvalControlReviewCaseInput.model_fields),
            {
                "source_text",
                "translation_text",
                "content_type",
                "brand_or_domain",
                "context_notes",
                "source_language",
                "target_locale",
            },
        )
        self.assertEqual(
            set(TerminologyControlDecision.model_fields),
            {
                "requires_external_evidence",
                "term_candidate",
                "evidence_need",
                "normative_claim",
                "reason",
            },
        )

    def test_terminology_control_true_requires_normative_claim(self) -> None:
        with self.assertRaisesRegex(
            ValidationError, "requires_external_evidence requires normative_claim=true"
        ):
            TerminologyControlDecision(
                requires_external_evidence=True,
                term_candidate="Record Meeting",
                evidence_need="Verify whether this span is an official product name.",
                normative_claim=False,
                reason="A product identity is present but the naming fact is unresolved.",
            )

    def test_terminology_control_false_invariant(self) -> None:
        decision = TerminologyControlDecision(
            requires_external_evidence=False,
            term_candidate=None,
            evidence_need=None,
            normative_claim=False,
            reason="No decision-material external terminology fact is needed.",
        )
        self.assertFalse(decision.normative_claim)
        with self.assertRaises(ValidationError):
            TerminologyControlDecision(
                requires_external_evidence=False,
                term_candidate="Delete",
                evidence_need=None,
                normative_claim=False,
                reason="Invalid false-state payload.",
            )
        with self.assertRaises(ValidationError):
            TerminologyControlDecision(
                requires_external_evidence=False,
                term_candidate=None,
                evidence_need=None,
                normative_claim=True,
                reason="Invalid false-state payload.",
            )

    def test_gate_1_core_input_is_instantiable_and_strict(self) -> None:
        value = ReviewCaseInput(
            source_text="  Buy now  ",
            translation="立即购买",
            content_type=ContentType.MARKETING,
        )
        self.assertEqual(value.source_text, "Buy now")
        with self.assertRaises(ValidationError):
            ReviewCaseInput.model_validate(
                {
                    "source_text": "x",
                    "translation": "译文",
                    "content_type": "marketing",
                }
            )

    def test_human_edit_requires_corrected_translation(self) -> None:
        with self.assertRaises(ValidationError):
            HumanReviewResult(
                case_id="case-1",
                review_mode=ReviewMode.OPERATIONAL_ASSISTED,
                human_terminology_severity=Severity.NEUTRAL,
                human_accuracy_severity=Severity.MAJOR,
                human_locale_severity=Severity.NEUTRAL,
                human_audience_severity=Severity.NEUTRAL,
                human_final_disposition=HumanDisposition.EDIT_REQUIRED,
                human_notes="Correction required.",
                reviewer_id="reviewer-1",
            )

    def test_all_gate_1_routing_models_are_instantiable(self) -> None:
        case = ReviewCase(
            source_text="Continue",
            translation="继续",
            content_type=ContentType.UI,
        )
        risk = RiskResult(
            case_id=case.case_id,
            risk_level=RiskLevel.LOW,
            reason="Low consequence UI copy.",
            model_version="test-model",
            prompt_version="risk-v1",
        )
        evaluation = DimensionEvaluation(
            case_id=case.case_id,
            dimension=Dimension.ACCURACY,
            severity=Severity.NEUTRAL,
            q1="No accuracy issue.",
            q2="No cost observed.",
            notes="Fixture.",
            dimension_specific=AccuracyDetails(
                adjacent_correction=None, boundary_risk=False
            ),
            requires_external_evidence=False,
            unresolved_external_support=False,
            model_version="test-model",
            prompt_version="accuracy-v1",
        )
        evidence = TerminologyEvidenceState(
            case_id=case.case_id,
            term_candidate="Continue",
            evidence_need="No evidence needed in fixture.",
            verified_evidence=[
                VerifiedEvidence(
                    case_id=case.case_id,
                    term_candidate="Continue",
                    provenance=EvidenceProvenance.GLOSSARY,
                    source_ref="glossary://fixture/continue",
                    content="Continue → 继续",
                    claim_key="continue",
                    claim_value="继续",
                    relevance_reason="Exact UI term match.",
                    context_match=True,
                )
            ],
            evidence_status=EvidenceStatus.SUFFICIENT,
            stop_action=EvidenceAction.STOP_SUFFICIENT,
            stop_reason="Existing evidence sufficient.",
        )
        reliability = ReliabilityDecision(
            case_id=case.case_id,
            dimension=Dimension.ACCURACY,
            case_risk=RiskLevel.LOW,
            policy_cell="ACCURACY×LOW",
            observed_agreement=1.0,
            sample_count=9,
            source_case_count=3,
            severity_support=SeverityCoverage.NEUTRAL_ONLY,
            verification_route=VerificationRoute.AUTO_TRUST,
            policy_reason="Fixture lookup.",
        )
        route = RouteDecision(
            case_id=case.case_id,
            final_policy_route=FinalPolicyRoute.AUTO_PASS,
            triggering_dimensions=[],
            blocking_dimensions=[],
            sample_audit_dimensions=[],
            route_reason_codes=["ALL_DIMENSIONS_NON_BLOCKING_AUTO_TRUST"],
        )
        sampling = SamplingDecision(
            case_id=case.case_id,
            eval_run_id="run-1",
            pool_size=0,
            sample_size=0,
            selected_for_audit=False,
            sampling_seed="fixed-seed",
            selection_reason="Case not in sample pool.",
        )
        human = HumanReviewResult(
            case_id=case.case_id,
            review_mode=ReviewMode.EVAL_BLIND,
            human_terminology_severity=Severity.NEUTRAL,
            human_accuracy_severity=Severity.NEUTRAL,
            human_locale_severity=Severity.NEUTRAL,
            human_audience_severity=Severity.NEUTRAL,
            human_final_disposition=HumanDisposition.APPROVE_AS_IS,
            human_notes="Independent fixture review.",
            reviewer_id="reviewer-1",
        )
        memory = MemoryWriteResult(
            case_id=case.case_id,
            memory_write_status=MemoryWriteStatus.WRITTEN,
            memory_id="memory-1",
            eligibility_reason="Human validated and eligible.",
            memory_snapshot_id="memory_snapshot_v1",
        )
        self.assertEqual(risk.case_id, evaluation.case_id)
        self.assertEqual(evidence.tool_call_count, 0)
        self.assertEqual(reliability.policy_source, "pilot_180")
        self.assertEqual(route.final_policy_route, FinalPolicyRoute.AUTO_PASS)
        self.assertFalse(sampling.selected_for_audit)
        self.assertEqual(human.case_id, memory.case_id)


if __name__ == "__main__":
    unittest.main()
