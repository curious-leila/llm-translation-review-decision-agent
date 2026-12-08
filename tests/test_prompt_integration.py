from __future__ import annotations

import hashlib
import copy
import tempfile
import unittest
from pathlib import Path

from review_triage.persistence import SQLiteRepository
from review_triage.llm import POST_EVAL_CONTROL_PROMPT_VERSION
from review_triage.prompts import (
    BASE_INPUT_FIELDS,
    BASE_OUTPUT_FIELDS,
    DIMENSION_OUTPUT_FIELDS,
    FROZEN_PROMPT_HASH_BY_DIMENSION,
    LEGACY_POST_EVAL_CONTROL_PROMPT_HASH,
    LEGACY_POST_EVAL_CONTROL_PROMPT_PATH,
    LEGACY_POST_EVAL_CONTROL_PROMPT_VERSION,
    POST_EVAL_CONTROL_PROMPT_HASH,
    POST_EVAL_CONTROL_PROMPT_PATH,
    POST_EVAL_CONTROL_V2_PROMPT_HASH,
    POST_EVAL_CONTROL_V2_PROMPT_PATH,
    POST_EVAL_CONTROL_V2_PROMPT_VERSION,
    POST_EVAL_CONTROL_V3_PROMPT_HASH,
    POST_EVAL_CONTROL_V3_PROMPT_PATH,
    POST_EVAL_CONTROL_V3_PROMPT_VERSION,
    PROMPT_FILENAME_BY_DIMENSION,
    PROMPT_VERSION_BY_DIMENSION,
    SEVERITY_TAXONOMY,
    PostEvalControlPromptLoader,
    PromptContractError,
    Project2PromptLoader,
)
from review_triage.schemas import Dimension, Severity
from review_triage.workflow import ReviewTriageWorkflow
from tests.helpers import FakeStructuredLLM


INPUT = {
    "source_text": "Continue",
    "translation": "继续",
    "content_type": "UI",
}


class Project2PromptIntegrationTests(unittest.TestCase):
    def test_control_loader_guards_and_renders_frozen_artifact(self) -> None:
        rendered = PostEvalControlPromptLoader().render({"sentinel": "控制输入"})
        self.assertEqual(rendered.prompt_version, POST_EVAL_CONTROL_PROMPT_VERSION)
        self.assertEqual(rendered.prompt_path, POST_EVAL_CONTROL_PROMPT_PATH)
        self.assertEqual(rendered.prompt_hash, POST_EVAL_CONTROL_PROMPT_HASH)
        self.assertIn('"sentinel": "控制输入"', rendered.user_prompt)

        source_path = Path(__file__).resolve().parents[1] / POST_EVAL_CONTROL_PROMPT_PATH
        with tempfile.TemporaryDirectory() as temporary_directory:
            changed_path = Path(temporary_directory) / source_path.name
            changed_path.write_bytes(source_path.read_bytes() + b"\n")
            with self.assertRaisesRegex(PromptContractError, "hash mismatch"):
                PostEvalControlPromptLoader(changed_path).render({})

    def test_control_history_remains_reproducible_and_v4_adds_exact_span_contract(self) -> None:
        self.assertEqual(
            LEGACY_POST_EVAL_CONTROL_PROMPT_VERSION,
            "node02_post_eval_control_v1",
        )
        self.assertEqual(
            LEGACY_POST_EVAL_CONTROL_PROMPT_HASH,
            "56f53ef43a615faa485193bd57def41a273f97f1e6e14319ab40037007cc448e",
        )
        legacy_path = Path(__file__).resolve().parents[1] / LEGACY_POST_EVAL_CONTROL_PROMPT_PATH
        self.assertEqual(
            hashlib.sha256(legacy_path.read_bytes()).hexdigest(),
            LEGACY_POST_EVAL_CONTROL_PROMPT_HASH,
        )
        v2_path = Path(__file__).resolve().parents[1] / POST_EVAL_CONTROL_V2_PROMPT_PATH
        self.assertEqual(
            hashlib.sha256(v2_path.read_bytes()).hexdigest(),
            POST_EVAL_CONTROL_V2_PROMPT_HASH,
        )
        rendered_v2 = PostEvalControlPromptLoader(
            prompt_version=POST_EVAL_CONTROL_V2_PROMPT_VERSION
        ).render(
            {
                "review_case": {
                    "source_text": "Your refund will be issued within 5–10 business days.",
                    "translation_text": "您的退款将在 5 至 10 个工作日内发放。",
                    "content_type": "CUSTOMER_SUPPORT",
                },
                "dimension_evaluations": [],
            }
        )
        self.assertEqual(
            rendered_v2.prompt_version,
            "node02_post_eval_control_v2",
        )
        self.assertEqual(rendered_v2.prompt_path, POST_EVAL_CONTROL_V2_PROMPT_PATH)
        self.assertIn("模型自行生成的规范性措辞", rendered_v2.system_prompt)
        self.assertIn("不足以证明 Case 存在 external normative fact", rendered_v2.system_prompt)

        v3_path = Path(__file__).resolve().parents[1] / POST_EVAL_CONTROL_V3_PROMPT_PATH
        self.assertEqual(
            hashlib.sha256(v3_path.read_bytes()).hexdigest(),
            POST_EVAL_CONTROL_V3_PROMPT_HASH,
        )
        rendered_v3 = PostEvalControlPromptLoader(
            prompt_version=POST_EVAL_CONTROL_V3_PROMPT_VERSION
        ).render(
            {
                "review_case": {
                    "source_text": "Record Meeting works differently.",
                    "translation_text": "录制会议的工作方式不同。",
                    "content_type": "MARKETING",
                    "brand_or_domain": "producthunt.com/products/recordmeeting",
                    "context_notes": None,
                },
                "dimension_evaluations": [],
            }
        )
        self.assertEqual(rendered_v3.prompt_version, "node02_post_eval_control_v3")
        self.assertIn("中性的业务 identity scope", rendered_v3.system_prompt)
        self.assertIn("可能改变当前 Terminology judgment", rendered_v3.system_prompt)
        self.assertIn("不得泄漏或臆测正确译法", rendered_v3.system_prompt)
        self.assertIn("不得自行补齐身份", rendered_v3.system_prompt)

        rendered_v4 = PostEvalControlPromptLoader().render(
            {
                "review_case": {
                    "source_text": "Save draft now.",
                    "translation_text": "立即保存草稿。",
                    "content_type": "UI",
                    "brand_or_domain": "example.test",
                    "context_notes": None,
                },
                "dimension_evaluations": [],
            }
        )
        self.assertEqual(rendered_v4.prompt_version, "node02_post_eval_control_v4")
        self.assertIn("最小、连续、原文精确术语片段", rendered_v4.system_prompt)
        self.assertIn("直接逐字复制自 `source_text`", rendered_v4.system_prompt)
        self.assertIn("原始大小写以及 `™`、`®`", rendered_v4.system_prompt)
        self.assertIn("不得添加括号说明", rendered_v4.system_prompt)
        self.assertIn("只能写入 `evidence_need`", rendered_v4.system_prompt)

    def test_loader_audits_all_four_empirical_baseline_contracts(self) -> None:
        prompts = Project2PromptLoader().load_all()
        self.assertEqual(set(prompts), set(Dimension))
        for dimension, prompt in prompts.items():
            self.assertEqual(prompt.prompt_version, PROMPT_VERSION_BY_DIMENSION[dimension])
            self.assertEqual(prompt.input_fields, BASE_INPUT_FIELDS)
            self.assertEqual(
                set(prompt.output_fields),
                set(BASE_OUTPUT_FIELDS).union(DIMENSION_OUTPUT_FIELDS[dimension]),
            )
            self.assertEqual(set(prompt.severity_taxonomy), set(SEVERITY_TAXONOMY))
            self.assertIn("你是出海内容本地化的翻译质量审校专家", prompt.system_prompt)
            self.assertEqual(len(prompt.prompt_hash), 64)

            path = Path(__file__).resolve().parents[1] / prompt.prompt_path
            self.assertEqual(
                prompt.prompt_hash,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                prompt.prompt_hash, FROZEN_PROMPT_HASH_BY_DIMENSION[dimension]
            )

    def test_fake_provider_receives_independent_rendered_prompts_and_base_payload(self) -> None:
        repository = SQLiteRepository(":memory:")
        llm = FakeStructuredLLM()
        try:
            result = ReviewTriageWorkflow(repository=repository, llm=llm).run(
                eval_run_id="prompt-plumbing",
                raw_input=INPUT,
            )
            self.assertIsNone(result.processing_error)
            quality_calls = [
                call
                for call in llm.calls
                if call["prompt"] is not None
                and hasattr(call["prompt"], "dimension")
            ]
            self.assertEqual(len(quality_calls), 4)
            self.assertEqual(
                {call["prompt"].dimension for call in quality_calls}, set(Dimension)
            )
            for call in quality_calls:
                prompt = call["prompt"]
                self.assertEqual(call["prompt_version"], prompt.prompt_version)
                self.assertEqual(set(call["payload"]), set(BASE_INPUT_FIELDS))
                self.assertEqual(call["payload"]["content_type"], "UI")
                normalized_user_prompt = prompt.user_prompt.replace("\r\n", "\n")
                self.assertIn("原文：\nContinue", normalized_user_prompt)
                self.assertIn("译文：\n继续", normalized_user_prompt)
                self.assertIn("内容类型：UI文本", prompt.user_prompt)
                self.assertNotIn("risk_level", call["payload"])
                self.assertNotIn("case_risk", call["payload"])

            control_calls = [
                call
                for call in llm.calls
                if call["prompt_version"] == POST_EVAL_CONTROL_PROMPT_VERSION
            ]
            self.assertEqual(len(control_calls), 1)
            self.assertEqual(
                control_calls[0]["prompt"].prompt_path,
                POST_EVAL_CONTROL_PROMPT_PATH,
            )
            self.assertEqual(
                control_calls[0]["prompt"].prompt_hash,
                POST_EVAL_CONTROL_PROMPT_HASH,
            )
            self.assertIn(
                '"source_text": "Continue"',
                control_calls[0]["prompt"].user_prompt,
            )
            self.assertNotIn("risk_level", control_calls[0]["payload"]["review_case"])
            self.assertNotIn("case_risk", control_calls[0]["payload"]["review_case"])
            self.assertEqual(
                len(control_calls[0]["payload"]["dimension_evaluations"]), 4
            )
            for control_evaluation in control_calls[0]["payload"][
                "dimension_evaluations"
            ]:
                self.assertIn("model_reported_sources", control_evaluation)
                self.assertNotIn("sources", control_evaluation)

            evaluations = {
                item.dimension: item for item in result.dimension_evaluations
            }
            for dimension, evaluation in evaluations.items():
                self.assertEqual(
                    evaluation.prompt_version,
                    PROMPT_VERSION_BY_DIMENSION[dimension],
                )
                self.assertEqual(
                    evaluation.prompt_path,
                    f"prompts/evaluator_baselines/{PROMPT_FILENAME_BY_DIMENSION[dimension]}",
                )
                self.assertEqual(len(evaluation.prompt_hash or ""), 64)
        finally:
            repository.close()

    def test_classifier_cannot_change_baseline_severity_q1_q2_or_notes(self) -> None:
        class CapturingFake(FakeStructuredLLM):
            def __init__(self) -> None:
                super().__init__(
                    severities={Dimension.ACCURACY: Severity.MAJOR},
                    unresolved_dimensions={Dimension.LOCALE},
                )
                self.baseline_control_input = None

            def invoke_structured(self, **kwargs):
                if kwargs["prompt_version"] == POST_EVAL_CONTROL_PROMPT_VERSION:
                    self.baseline_control_input = copy.deepcopy(
                        kwargs["payload"]["dimension_evaluations"]
                    )
                return super().invoke_structured(**kwargs)

        repository = SQLiteRepository(":memory:")
        llm = CapturingFake()
        try:
            result = ReviewTriageWorkflow(repository=repository, llm=llm).run(
                eval_run_id="baseline-immutability", raw_input=INPUT
            )
            self.assertIsNone(result.processing_error)
            before = {
                item["dimension"]: (
                    item["severity"], item["q1"], item["q2"], item["notes"]
                )
                for item in llm.baseline_control_input
            }
            after = {
                item.dimension.value: (
                    item.severity.value, item.q1, item.q2, item.notes
                )
                for item in result.dimension_evaluations
            }
            self.assertEqual(before, after)
            locale = next(
                item
                for item in result.dimension_evaluations
                if item.dimension == Dimension.LOCALE
            )
            self.assertTrue(locale.unresolved_external_support)
        finally:
            repository.close()

    def test_prompt_metadata_is_persisted_in_evaluation_and_node_audit_logs(self) -> None:
        repository = SQLiteRepository(":memory:")
        try:
            result = ReviewTriageWorkflow(
                repository=repository, llm=FakeStructuredLLM()
            ).run(eval_run_id="prompt-audit", raw_input=INPUT)
            self.assertIsNone(result.processing_error)
            evaluation_rows = repository.fetch_all(
                "SELECT dimension, prompt_version, prompt_path, prompt_hash "
                "FROM dimension_evaluations ORDER BY dimension"
            )
            node_rows = repository.fetch_all(
                "SELECT node_name, prompt_version, prompt_path, prompt_hash "
                "FROM node_audit_logs WHERE node_name IN "
                "('NODE-02-TERMINOLOGY', 'NODE-02-ACCURACY', "
                "'NODE-02-LOCALE', 'NODE-02-AUDIENCE') "
                "ORDER BY node_name"
            )
            self.assertEqual(len(evaluation_rows), 4)
            self.assertEqual(len(node_rows), 4)
            for row in [*evaluation_rows, *node_rows]:
                self.assertTrue(row["prompt_version"].startswith("evaluator_"))
                self.assertTrue(row["prompt_path"].startswith("prompts/evaluator_baselines/"))
                self.assertEqual(len(row["prompt_hash"]), 64)
            control_row = repository.fetch_all(
                "SELECT prompt_version, prompt_path, prompt_hash "
                "FROM node_audit_logs "
                "WHERE node_name='NODE-02-POST-EVAL-CONTROL'"
            )[0]
            self.assertEqual(
                control_row["prompt_version"], POST_EVAL_CONTROL_PROMPT_VERSION
            )
            self.assertEqual(control_row["prompt_path"], POST_EVAL_CONTROL_PROMPT_PATH)
            self.assertEqual(control_row["prompt_hash"], POST_EVAL_CONTROL_PROMPT_HASH)
        finally:
            repository.close()

    def test_control_output_missing_safety_fields_fails_explicitly(self) -> None:
        class IncompleteControlFake(FakeStructuredLLM):
            def invoke_structured(self, **kwargs):
                response = super().invoke_structured(**kwargs)
                if kwargs["prompt_version"] == POST_EVAL_CONTROL_PROMPT_VERSION:
                    response["accuracy"].pop("unresolved_external_support")
                return response

        repository = SQLiteRepository(":memory:")
        try:
            result = ReviewTriageWorkflow(
                repository=repository, llm=IncompleteControlFake()
            ).run(eval_run_id="incomplete-control", raw_input=INPUT)
            self.assertIsNotNone(result.processing_error)
            self.assertEqual(result.processing_error.error_code, "LLM_SCHEMA_MISMATCH")
            self.assertEqual(result.processing_error.safe_disposition, "STOP_PROCESSING")
            self.assertIsNone(result.route_decision)
            self.assertEqual(
                repository.fetch_all(
                    "SELECT COUNT(*) AS count FROM routing_decisions"
                )[0]["count"],
                0,
            )
        finally:
            repository.close()

    def test_control_api_and_invalid_json_fail_closed(self) -> None:
        for error_kind in ("api", "json"):
            with self.subTest(error_kind=error_kind):
                class BrokenControlFake(FakeStructuredLLM):
                    def invoke_structured(self, **kwargs):
                        if kwargs["prompt_version"] == POST_EVAL_CONTROL_PROMPT_VERSION:
                            if error_kind == "api":
                                raise ConnectionError("control provider unavailable")
                            return "{invalid-control-json"
                        return super().invoke_structured(**kwargs)

                repository = SQLiteRepository(":memory:")
                try:
                    result = ReviewTriageWorkflow(
                        repository=repository, llm=BrokenControlFake()
                    ).run(eval_run_id=f"control-{error_kind}", raw_input=INPUT)
                    self.assertIsNotNone(result.processing_error)
                    self.assertEqual(
                        result.processing_error.error_code,
                        "LLM_API_FAILURE" if error_kind == "api" else "LLM_INVALID_JSON",
                    )
                    self.assertEqual(
                        result.processing_error.node_name,
                        "NODE-02-POST-EVAL-CONTROL",
                    )
                    self.assertEqual(
                        result.processing_error.safe_disposition,
                        "STOP_PROCESSING",
                    )
                    self.assertIsNone(result.route_decision)
                    self.assertEqual(
                        repository.fetch_all(
                            "SELECT COUNT(*) AS count FROM routing_decisions"
                        )[0]["count"],
                        0,
                    )
                finally:
                    repository.close()


if __name__ == "__main__":
    unittest.main()
