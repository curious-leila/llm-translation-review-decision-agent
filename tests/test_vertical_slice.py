from __future__ import annotations

import json
import unittest

from review_triage.persistence import SQLiteRepository
from review_triage.schemas import (
    Dimension,
    FinalPolicyRoute,
    HumanDisposition,
    HumanReviewSubmission,
    MemoryWriteStatus,
    ReviewMode,
    Severity,
)
from review_triage.service import ReviewTriageService
from review_triage.workflow import ReviewTriageWorkflow
from tests.helpers import FakeStructuredLLM


class Gate7VerticalSliceTests(unittest.TestCase):
    def test_input_to_human_memory_sqlite_closed_loop(self) -> None:
        repository = SQLiteRepository(":memory:")
        try:
            llm = FakeStructuredLLM(
                risk_level="HIGH",
                severities={Dimension.ACCURACY: Severity.MAJOR},
            )
            service = ReviewTriageService(
                workflow=ReviewTriageWorkflow(repository=repository, llm=llm),
                repository=repository,
            )
            automated = service.process_case(
                eval_run_id="gate-7-real-case",
                raw_input={
                    "source_text": "Delete all workspace data permanently",
                    "translation": "删除工作区数据",
                    "content_type": "UI",
                    "brand_or_domain": "Acme Workspace",
                    "context_notes": "Irreversible account administration action.",
                },
            )
            self.assertEqual(
                automated.route_decision.final_policy_route,
                FinalPolicyRoute.HUMAN_REQUIRED,
            )
            self.assertIn(
                "ACCURACY_BLOCKING_SEVERITY",
                automated.route_decision.route_reason_codes,
            )
            closure = service.complete_human_case(
                automated=automated,
                submission=HumanReviewSubmission(
                    review_mode=ReviewMode.OPERATIONAL_ASSISTED,
                    human_terminology_severity=Severity.NEUTRAL,
                    human_accuracy_severity=Severity.MAJOR,
                    human_locale_severity=Severity.NEUTRAL,
                    human_audience_severity=Severity.NEUTRAL,
                    human_final_disposition=HumanDisposition.EDIT_REQUIRED,
                    human_corrected_translation="永久删除所有工作区数据",
                    human_notes=(
                        "Accuracy is Major because the translation omitted both "
                        "'all' and 'permanently'."
                    ),
                    reviewer_id="gate-7-reviewer",
                ),
                memory_write_allowed=True,
                is_frozen_holdout=False,
                memory_snapshot_id="memory_snapshot_v1",
            )
            self.assertEqual(
                closure.memory_write.memory_write_status,
                MemoryWriteStatus.WRITTEN,
            )

            expected_counts = {
                "review_cases": 1,
                "risk_results": 1,
                "dimension_evaluations": 4,
                "reliability_decisions": 4,
                "routing_decisions": 1,
                "human_feedback": 1,
                "case_memory": 1,
            }
            for table, expected in expected_counts.items():
                count = repository.fetch_all(
                    f"SELECT COUNT(*) count FROM {table}"
                )[0]["count"]
                self.assertEqual(count, expected, table)

            risk = repository.fetch_all(
                "SELECT risk_level FROM risk_results"
            )[0]["risk_level"]
            accuracy_policy = repository.fetch_all(
                "SELECT verification_route FROM reliability_decisions "
                "WHERE dimension='ACCURACY'"
            )[0]["verification_route"]
            routing = repository.fetch_all(
                "SELECT final_policy_route, route_reason_codes_json "
                "FROM routing_decisions"
            )[0]
            memory_payload = json.loads(
                repository.fetch_all("SELECT payload_json FROM case_memory")[0][
                    "payload_json"
                ]
            )
            self.assertEqual(risk, "HIGH")
            self.assertEqual(accuracy_policy, "SAMPLE_AUDIT")
            self.assertEqual(routing["final_policy_route"], "HUMAN_REQUIRED")
            self.assertIn(
                "ACCURACY_BLOCKING_SEVERITY",
                routing["route_reason_codes_json"],
            )
            self.assertEqual(
                memory_payload["validated_translation"],
                "永久删除所有工作区数据",
            )

            node_names = [
                row["node_name"]
                for row in repository.fetch_all(
                    "SELECT node_name FROM node_audit_logs ORDER BY audit_id"
                )
            ]
            self.assertEqual(node_names[0:2], ["NODE-00", "NODE-01"])
            self.assertIn("NODE-04", node_names)
            self.assertIn("NODE-05", node_names)
            self.assertEqual(node_names[-2:], ["NODE-07", "NODE-08"])
            eval_status = repository.fetch_all(
                "SELECT status FROM eval_runs WHERE eval_run_id='gate-7-real-case'"
            )[0]["status"]
            self.assertEqual(eval_status, "HUMAN_REVIEW_COMPLETED")
        finally:
            repository.close()


if __name__ == "__main__":
    unittest.main()
