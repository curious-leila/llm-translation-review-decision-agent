from __future__ import annotations

import random
import unittest

from review_triage.errors import PolicyConfigurationError
from review_triage.persistence import SQLiteRepository
from review_triage.sampling import node_06_sample_batch
from review_triage.schemas import FinalPolicyRoute, RouteDecision


def route(case_id: str, value: FinalPolicyRoute) -> RouteDecision:
    return RouteDecision(
        case_id=case_id,
        final_policy_route=value,
        triggering_dimensions=[],
        blocking_dimensions=[],
        sample_audit_dimensions=[],
        route_reason_codes=["fixture"],
    )


class SamplingTests(unittest.TestCase):
    def test_zero_pool_has_zero_sample(self) -> None:
        result = node_06_sample_batch(
            eval_run_id="run-1",
            route_decisions=[route("auto", FinalPolicyRoute.AUTO_PASS)],
        )
        self.assertEqual(result.pool_size, 0)
        self.assertEqual(result.sample_size, 0)
        self.assertEqual(result.decisions, [])

    def test_ceil_sample_sizes(self) -> None:
        for pool_size, expected in [(3, 1), (9, 1), (10, 1), (11, 2)]:
            with self.subTest(pool_size=pool_size):
                result = node_06_sample_batch(
                    eval_run_id=f"run-{pool_size}",
                    route_decisions=[
                        route(f"case-{index}", FinalPolicyRoute.SAMPLE_POOL)
                        for index in range(pool_size)
                    ],
                )
                self.assertEqual(result.pool_size, pool_size)
                self.assertEqual(result.sample_size, expected)
                self.assertEqual(
                    sum(item.selected_for_audit for item in result.decisions), expected
                )

    def test_input_order_does_not_change_selection(self) -> None:
        decisions = [
            route(f"case-{index:02d}", FinalPolicyRoute.SAMPLE_POOL)
            for index in range(25)
        ]
        first = node_06_sample_batch(
            eval_run_id="run-order", route_decisions=decisions
        )
        random.Random(812).shuffle(decisions)
        second = node_06_sample_batch(
            eval_run_id="run-order", route_decisions=decisions
        )
        self.assertEqual(first.selected_case_ids, second.selected_case_ids)
        self.assertEqual(first.sample_size, 3)

    def test_repeat_is_stable_and_non_pool_cases_are_excluded(self) -> None:
        decisions = [
            route("sample-a", FinalPolicyRoute.SAMPLE_POOL),
            route("sample-b", FinalPolicyRoute.SAMPLE_POOL),
            route("human", FinalPolicyRoute.HUMAN_REQUIRED),
            route("auto", FinalPolicyRoute.AUTO_PASS),
        ]
        first = node_06_sample_batch(
            eval_run_id="run-repeat", route_decisions=decisions
        )
        second = node_06_sample_batch(
            eval_run_id="run-repeat", route_decisions=decisions
        )
        self.assertEqual(first.selected_case_ids, second.selected_case_ids)
        self.assertEqual(set(first.pool_case_ids), {"sample-a", "sample-b"})
        self.assertNotIn("human", first.pool_case_ids)
        self.assertNotIn("auto", first.pool_case_ids)

    def test_duplicate_case_identity_is_rejected(self) -> None:
        with self.assertRaises(PolicyConfigurationError):
            node_06_sample_batch(
                eval_run_id="run-duplicate",
                route_decisions=[
                    route("same", FinalPolicyRoute.SAMPLE_POOL),
                    route("same", FinalPolicyRoute.SAMPLE_POOL),
                ],
            )

    def test_sqlite_records_batch_decisions_and_audit(self) -> None:
        repository = SQLiteRepository(":memory:")
        try:
            result = node_06_sample_batch(
                eval_run_id="run-db",
                route_decisions=[
                    route(f"case-{index}", FinalPolicyRoute.SAMPLE_POOL)
                    for index in range(11)
                ],
            )
            repository.start_eval_run("run-db")
            repository.save_sampling_batch(result)
            repository.log_sampling_batch(result)
            rows = repository.fetch_all(
                "SELECT selected_for_audit, pool_size, sample_size, sampling_seed "
                "FROM sampling_decisions"
            )
            self.assertEqual(len(rows), 11)
            self.assertEqual(sum(row["selected_for_audit"] for row in rows), 2)
            self.assertTrue(all(row["pool_size"] == 11 for row in rows))
            audit = repository.fetch_all(
                "SELECT reason_code, policy_version FROM node_audit_logs "
                "WHERE node_name='NODE-06'"
            )[0]
            self.assertEqual(audit["reason_code"], "STABLE_DETERMINISTIC_SAMPLE")
            self.assertEqual(audit["policy_version"], "sample_audit_v1")
        finally:
            repository.close()


if __name__ == "__main__":
    unittest.main()
