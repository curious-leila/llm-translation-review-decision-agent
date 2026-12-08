from __future__ import annotations

import unittest

from review_triage.demo.contracts import (
    ReviewDimensionDTO,
    ReviewResultDTO,
    ReviewRouteDTO,
    build_review_agent_trajectory,
)
from review_triage.schemas import (
    Dimension,
    FinalPolicyRoute,
    ProcessingStatus,
)


def _dimension(dimension: Dimension, severity: str) -> ReviewDimensionDTO:
    return ReviewDimensionDTO(
        dimension=dimension,
        severity=severity,
        q1="",
        q2="",
        notes="",
        requires_external_evidence=False,
        unresolved_external_support=False,
        details={},
    )


class DemoTrajectoryCopyTest(unittest.TestCase):
    def test_blocking_severity_explains_human_review_despite_auto_trust(self) -> None:
        dimensions = [
            _dimension(Dimension.TERMINOLOGY, "Neutral"),
            _dimension(Dimension.ACCURACY, "Major"),
            _dimension(Dimension.LOCALE, "Neutral"),
            _dimension(Dimension.AUDIENCE, "Neutral"),
        ]
        route = ReviewRouteDTO(
            code=FinalPolicyRoute.HUMAN_REQUIRED,
            label_zh="必须人工复核",
            triggering_dimensions=[Dimension.ACCURACY],
            blocking_dimensions=[Dimension.ACCURACY],
            sample_audit_dimensions=[],
        )
        result = ReviewResultDTO(
            case_id="case-1",
            processing_status=ProcessingStatus.ROUTED,
            case=None,
            risk=None,
            final_route=route,
            route_reason_codes=["ACCURACY_BLOCKING_SEVERITY"],
            dimensions=dimensions,
            reliability_decisions=[],
            post_eval_control=None,
            evidence=None,
            processing_error=None,
        )

        trajectory = build_review_agent_trajectory(result)
        steps = {step.step_id: step for step in trajectory.steps}

        self.assertIn("Major（阻断级）", steps["risk-and-quality"].summary_zh)
        self.assertIn(
            "ACCURACY 为 Major（阻断级）问题",
            steps["final-route"].summary_zh,
        )
        self.assertIn("人工复核", steps["final-route"].summary_zh)


if __name__ == "__main__":
    unittest.main()
