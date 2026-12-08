from __future__ import annotations

import unittest

from pydantic import ValidationError

from review_triage.schemas import Day2HumanGroundTruthAnnotation


class Day2HumanGroundTruthContractTests(unittest.TestCase):
    def payload(self) -> dict[str, object]:
        return {
            "human_terminology_severity": "Neutral",
            "human_accuracy_severity": "Minor",
            "human_locale_severity": "Major",
            "human_audience_severity": "Critical",
            "human_final_disposition": "APPROVE_AS_IS",
            "external_support_required_by_dimension": {
                "terminology": True,
                "accuracy": False,
                "locale": True,
                "audience": False,
            },
        }

    def test_completed_annotation_requires_strict_boolean_evidence_need_fields(self) -> None:
        annotation = Day2HumanGroundTruthAnnotation.model_validate(self.payload())
        self.assertIs(annotation.external_support_required_by_dimension.terminology, True)
        self.assertIs(annotation.external_support_required_by_dimension.accuracy, False)

    def test_null_or_blank_evidence_need_is_invalid_for_completed_annotation(self) -> None:
        for invalid in (None, ""):
            payload = self.payload()
            payload["external_support_required_by_dimension"] = {
                "terminology": invalid,
                "accuracy": False,
                "locale": False,
                "audience": False,
            }
            with self.assertRaises(ValidationError):
                Day2HumanGroundTruthAnnotation.model_validate(payload)


if __name__ == "__main__":
    unittest.main()
