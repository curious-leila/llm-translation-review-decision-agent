from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from review_triage.evidence import (
    ASSESSMENT_PROMPT_VERSION,
    ACTION_PROMPT_VERSION,
    LLMEvidenceActionSelector,
    LLMEvidenceCandidateAssessor,
)
from review_triage.llm import (
    RiskLLMOutput,
    invoke_final_terminology_evaluator,
    invoke_risk_classifier,
)
from review_triage.prompts import (
    POST_EVAL_CONTROL_PROMPT_VERSION,
    POST_EVAL_CONTROL_V3_PROMPT_VERSION,
    PROJECT3_PROMPT_HASH_BY_VERSION,
    PROJECT3_PROMPT_PATH_BY_VERSION,
    PROJECT3_PROMPT_PLACEHOLDER_BY_VERSION,
    Project3PromptRegistry,
    PromptContractError,
)
from review_triage.schemas import (
    ContentType,
    EvidenceCandidate,
    EvidenceProvenance,
    QualityEvaluationInput,
    RiskClassificationInput,
    TerminologyEvidenceState,
    VerifiedEvidence,
)
from review_triage.persistence import SQLiteRepository
from review_triage.evidence_tools import ControlledEvidenceTools
from review_triage.workflow import ReviewTriageWorkflow
from tests.helpers import FakeStructuredLLM


NEW_VERSIONS = {
    "node01_risk_classifier_v3",
    "node03_evidence_action_selector_v1",
    "node03_evidence_assessor_v1",
    "node02a_terminology_final_v1",
}
LEGACY_VERSIONS = {
    "node01_risk_classifier_v1",
    "node01_risk_classifier_v2",
    "node02_post_eval_control_v1",
    "node02_post_eval_control_v2",
    POST_EVAL_CONTROL_V3_PROMPT_VERSION,
}


class Project3PromptRegistryTests(unittest.TestCase):
    def test_registry_hash_guards_all_project3_artifacts(self) -> None:
        self.assertEqual(
            set(PROJECT3_PROMPT_PATH_BY_VERSION),
            LEGACY_VERSIONS | NEW_VERSIONS | {POST_EVAL_CONTROL_PROMPT_VERSION},
        )
        root = Path(__file__).resolve().parents[1]
        registry = Project3PromptRegistry(root)
        for version, path_value in PROJECT3_PROMPT_PATH_BY_VERSION.items():
            path = root / path_value
            actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(actual_hash, PROJECT3_PROMPT_HASH_BY_VERSION[version])
            rendered = registry.render(version, {"sentinel": version})
            self.assertEqual(rendered.prompt_version, version)
            self.assertEqual(rendered.prompt_path, path_value)
            self.assertEqual(rendered.prompt_hash, actual_hash)
            self.assertIn('"sentinel"', rendered.user_prompt)
            self.assertIn(PROJECT3_PROMPT_PLACEHOLDER_BY_VERSION[version], path.read_text(encoding="utf-8"))

    def test_node01_v3_preserves_history_and_clarifies_context_boundary(self) -> None:
        self.assertEqual(
            PROJECT3_PROMPT_HASH_BY_VERSION["node01_risk_classifier_v1"],
            "6ddc30b3d9451632b0d03fe6c046dfae727e8d0cf298488b4e1b5b30f36a5e79",
        )
        self.assertEqual(
            PROJECT3_PROMPT_HASH_BY_VERSION["node01_risk_classifier_v2"],
            "9d21864d0e27c3164c5df320ad5307e0eb9063996d43901837f9b8b7d23a7f92",
        )
        prompt = Project3PromptRegistry().render(
            "node01_risk_classifier_v3",
            {
                "source_text": "Your refund will be issued within 5–10 business days.",
                "content_type": "CUSTOMER_SUPPORT",
                "brand_or_domain": None,
                "context_notes": None,
                "source_language": "en",
                "target_locale": "zh-CN",
            },
        )
        self.assertIn("必须使用简体中文（zh-CN）", prompt.system_prompt)
        self.assertIn("不得仅因为可选的 `brand_or_domain`", prompt.system_prompt)
        self.assertIn("组织特定政策、法律或合同细节", prompt.system_prompt)
        self.assertIn("必须基于这些已知信息", prompt.system_prompt)
        self.assertIn("实质阻止你在 `HIGH`、`MEDIUM`、`LOW` 之间", prompt.system_prompt)
        self.assertEqual(
            set(RiskLLMOutput.model_fields),
            {
                "risk_level",
                "risk_factors",
                "reason",
                "missing_context_fields",
                "clarification_question",
            },
        )

    def test_registry_rejects_changed_bytes(self) -> None:
        root = Path(__file__).resolve().parents[1]
        version = "node01_risk_classifier_v1"
        source = root / PROJECT3_PROMPT_PATH_BY_VERSION[version]
        with tempfile.TemporaryDirectory() as directory:
            changed_root = Path(directory)
            changed = changed_root / PROJECT3_PROMPT_PATH_BY_VERSION[version]
            changed.parent.mkdir(parents=True)
            changed.write_bytes(source.read_bytes() + b"\n")
            with self.assertRaisesRegex(PromptContractError, "hash mismatch"):
                Project3PromptRegistry(changed_root).render(version, {})

    def test_fake_provider_receives_risk_and_final_terminology_prompts(self) -> None:
        llm = FakeStructuredLLM()
        risk = invoke_risk_classifier(
            llm,
            case_id="case-risk",
            payload=RiskClassificationInput(
                source_text="Continue",
                content_type=ContentType.UI,
            ),
        )
        self.assertEqual(risk.prompt_version, "node01_risk_classifier_v3")
        self.assertIn("必须使用简体中文（zh-CN）", llm.calls[0]["prompt"].system_prompt)
        self.assertEqual(risk.prompt_hash, PROJECT3_PROMPT_HASH_BY_VERSION[risk.prompt_version])

        evidence = VerifiedEvidence(
            case_id="case-final",
            term_candidate="Continue",
            provenance=EvidenceProvenance.OFFICIAL_DOCS,
            source_ref="official://fixture",
            content="Approved UI term: 继续",
            claim_key="Continue",
            claim_value="继续",
            relevance_reason="Exact synthetic match.",
            context_match=True,
            is_official_source=True,
            supports_normative_claim=True,
        )
        final = invoke_final_terminology_evaluator(
            llm,
            case_id="case-final",
            payload=QualityEvaluationInput(
                source_text="Continue",
                translation_text="继续",
                content_type=ContentType.UI,
            ),
            verified_evidence=[evidence],
        )
        self.assertEqual(final.prompt_version, "node02a_terminology_final_v1")
        self.assertEqual(final.prompt_hash, PROJECT3_PROMPT_HASH_BY_VERSION[final.prompt_version])
        calls = {call["prompt_version"]: call for call in llm.calls}
        for version in {risk.prompt_version, final.prompt_version}:
            self.assertIsNotNone(calls[version]["prompt"])
            self.assertEqual(calls[version]["prompt"].prompt_version, version)
        self.assertNotIn("risk_level", calls[final.prompt_version]["payload"])

    def test_fake_provider_receives_both_evidence_prompts(self) -> None:
        llm = FakeStructuredLLM()
        state = TerminologyEvidenceState(
            case_id="case-evidence",
            term_candidate="Continue",
            evidence_need="official UI term",
            normative_claim=True,
        )
        action = LLMEvidenceActionSelector(llm).select_action(state)
        self.assertEqual(action.prompt_version, ACTION_PROMPT_VERSION)
        self.assertEqual(action.prompt_hash, PROJECT3_PROMPT_HASH_BY_VERSION[ACTION_PROMPT_VERSION])

        candidate = EvidenceCandidate(
            candidate_id="candidate-1",
            term_candidate="Continue",
            provenance=EvidenceProvenance.OFFICIAL_DOCS,
            source_ref="official://fixture",
            content="Approved UI term: 继续",
            claim_key="Continue",
            claim_value="继续",
            is_official_source=True,
            supports_normative_claim=True,
        )
        assessment = LLMEvidenceCandidateAssessor(llm).assess(
            state=state, candidates=[candidate]
        )
        self.assertEqual(assessment.prompt_version, ASSESSMENT_PROMPT_VERSION)
        self.assertEqual(
            assessment.prompt_hash,
            PROJECT3_PROMPT_HASH_BY_VERSION[ASSESSMENT_PROMPT_VERSION],
        )
        calls = {call["prompt_version"]: call for call in llm.calls}
        for version in {ACTION_PROMPT_VERSION, ASSESSMENT_PROMPT_VERSION}:
            self.assertIsNotNone(calls[version]["prompt"])
            self.assertEqual(calls[version]["prompt"].prompt_version, version)

    def test_workflow_persists_project3_prompt_metadata(self) -> None:
        repository = SQLiteRepository(":memory:")
        llm = FakeStructuredLLM(terminology_requires_evidence=True)
        tools = ControlledEvidenceTools(
            official_docs=[EvidenceCandidate(
                candidate_id="official-hit",
                term_candidate="Continue",
                provenance=EvidenceProvenance.OFFICIAL_DOCS,
                source_ref="official://fixture",
                content="Approved UI term: 继续",
                claim_key="Continue",
                claim_value="继续",
                is_official_source=True,
                supports_normative_claim=True,
            )]
        )
        try:
            result = ReviewTriageWorkflow(
                repository=repository,
                llm=llm,
                evidence_tools=tools,
            ).run(
                eval_run_id="project3-prompt-audit",
                raw_input={
                    "source_text": "Continue",
                    "translation": "继续",
                    "content_type": "UI",
                },
            )
            self.assertIsNone(result.processing_error)
            risk_row = repository.fetch_all(
                "SELECT prompt_version, prompt_path, prompt_hash FROM risk_results"
            )[0]
            self.assertEqual(risk_row["prompt_version"], "node01_risk_classifier_v3")
            self.assertEqual(
                risk_row["prompt_hash"],
                PROJECT3_PROMPT_HASH_BY_VERSION[risk_row["prompt_version"]],
            )
            action_rows = repository.fetch_all(
                "SELECT prompt_version, prompt_path, prompt_hash "
                "FROM evidence_action_decisions ORDER BY sequence_number"
            )
            self.assertEqual(len(action_rows), 1)
            for row in action_rows:
                self.assertEqual(
                    row["prompt_version"], "node03_evidence_action_selector_v1"
                )
                self.assertEqual(
                    row["prompt_hash"],
                    PROJECT3_PROMPT_HASH_BY_VERSION[row["prompt_version"]],
                )
            assessment_row = repository.fetch_all(
                "SELECT prompt_version, prompt_path, prompt_hash "
                "FROM evidence_assessments"
            )[0]
            self.assertEqual(
                assessment_row["prompt_version"], "node03_evidence_assessor_v1"
            )
            self.assertEqual(
                assessment_row["prompt_hash"],
                PROJECT3_PROMPT_HASH_BY_VERSION[
                    assessment_row["prompt_version"]
                ],
            )
            final_row = repository.fetch_all(
                "SELECT prompt_version, prompt_path, prompt_hash "
                "FROM dimension_evaluations "
                "WHERE prompt_version='node02a_terminology_final_v1'"
            )[0]
            self.assertEqual(
                final_row["prompt_hash"],
                PROJECT3_PROMPT_HASH_BY_VERSION[final_row["prompt_version"]],
            )
            invoked_versions = {call["prompt_version"] for call in llm.calls}
            self.assertTrue(NEW_VERSIONS.issubset(invoked_versions))
            for call in llm.calls:
                self.assertIsNotNone(call["prompt"])
        finally:
            repository.close()


if __name__ == "__main__":
    unittest.main()
