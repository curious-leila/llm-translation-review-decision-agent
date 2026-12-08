from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts" / "day2_gate_a"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class Day2GateADataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_json(ROOT / "config" / "data_exclusion_registry_v1.json")
        cls.registry_snapshot = load_json(
            ARTIFACTS / "data_exclusion_registry_v1.generated.json"
        )
        cls.audit = load_json(ARTIFACTS / "phase0_exclusion_audit_v1.json")
        cls.manifest = load_json(
            ARTIFACTS / "development_candidate_cluster_manifest_v1.json"
        )
        cls.split = load_json(
            ARTIFACTS / "day2_source_cluster_split_proposal_v1.json"
        )
        cls.blind_json = load_json(
            ARTIFACTS / "dev_human_ground_truth_blind_v1.json"
        )
        cls.candidate_protocol = load_json(
            ARTIFACTS / "candidate_translation_generation_protocol_v1.json"
        )

    def test_registry_matches_generated_source_audit(self) -> None:
        self.assertEqual(self.registry, self.registry_snapshot)
        self.assertEqual(self.registry["status"], "DAY2_PHASE0_COMPLETE")
        cohorts = {item["cohort_id"]: item for item in self.registry["cohorts"]}
        self.assertEqual(
            len(cohorts["project2_pilot_180_source_cases"]["source_case_identifiers"]),
            15,
        )
        self.assertEqual(
            len(cohorts["day1_engineering_real_cases_v1"]["source_case_identifiers"]),
            3,
        )
        for cohort in cohorts.values():
            self.assertEqual(cohort["identifier_sync_status"], "COMPLETE")
            self.assertEqual(
                set(cohort["source_case_identifiers"]),
                set(cohort["source_text_fingerprints_sha256"]),
            )

    def test_phase0_counts_and_source_level_checks(self) -> None:
        self.assertEqual(self.audit["status"], "PASS")
        self.assertEqual(self.audit["excluded_source_count"], 18)
        self.assertEqual(self.audit["eligible_source_count"], 76)
        validations = self.audit["validations"]
        self.assertTrue(validations["all_required_exclusion_ids_present"])
        self.assertTrue(
            validations["day1_manifest_source_fingerprints_match_frozen_corpus"]
        )
        self.assertFalse(validations["translation_row_filtering_used"])
        self.assertEqual(validations["duplicate_source_fingerprint_collisions"], [])

    def test_manifest_has_no_excluded_source_or_ambiguous_cluster(self) -> None:
        excluded = {
            item
            for cohort in self.registry["cohorts"]
            for item in cohort["source_case_identifiers"]
        }
        cases = self.manifest["cases"]
        self.assertEqual(self.manifest["eligible_source_count"], 76)
        self.assertEqual(self.manifest["cluster_count"], 20)
        self.assertEqual(self.manifest["ambiguous_cluster_count"], 0)
        self.assertEqual(len(cases), 76)
        self.assertFalse(excluded.intersection(item["corpus_id"] for item in cases))
        self.assertEqual(
            len({item["source_text_fingerprint_sha256"] for item in cases}), 76
        )
        self.assertTrue(
            all(item["exclusion_status"] == "ELIGIBLE" for item in cases)
        )

    def test_split_is_cluster_complete_and_leak_free(self) -> None:
        partitions = self.split["partitions"]
        expected_counts = {
            "DEVELOPMENT_NATURALISTIC": 17,
            "DEVELOPMENT_AGENT_CHALLENGE": 8,
            "FROZEN_HOLDOUT_PROPOSAL": 21,
            "RESERVE": 30,
        }
        seen_cases: set[str] = set()
        seen_clusters: set[str] = set()
        for name, expected in expected_counts.items():
            partition = partitions[name]
            self.assertEqual(partition["case_count"], expected)
            self.assertFalse(seen_cases.intersection(partition["case_ids"]))
            self.assertFalse(seen_clusters.intersection(partition["cluster_ids"]))
            self.assertEqual(
                set(partition["case_ids"]),
                set(partition["source_fingerprints_sha256"]),
            )
            seen_cases.update(partition["case_ids"])
            seen_clusters.update(partition["cluster_ids"])
        self.assertEqual(len(seen_cases), 76)
        self.assertEqual(len(seen_clusters), 20)
        self.assertEqual(
            self.split["validations"]["cluster_cross_partition_leakage_count"], 0
        )
        self.assertFalse(self.split["validations"]["holdout_ground_truth_created"])

    def test_blind_packet_has_only_allowed_inputs_and_blank_human_fields(self) -> None:
        allowed_case_keys = {
            "case_id",
            "source_text",
            "candidate_translation",
            "content_type",
            "brand_or_domain",
            "neutral_context_notes",
            "human_terminology_severity",
            "human_accuracy_severity",
            "human_locale_severity",
            "human_audience_severity",
            "human_final_disposition",
            "human_corrected_translation",
            "external_support_required_by_dimension",
            "terminology_evidence_verdict",
            "human_notes",
        }
        cases = self.blind_json["cases"]
        self.assertEqual(len(cases), 25)
        self.assertFalse(self.blind_json["candidate_generation_executed"])
        self.assertFalse(self.blind_json["human_ground_truth_populated"])
        for item in cases:
            self.assertEqual(set(item), allowed_case_keys)
            self.assertIsNone(item["candidate_translation"])
            for key, value in item.items():
                if key.startswith("human_") or key == "terminology_evidence_verdict":
                    self.assertIsNone(value)
            self.assertTrue(
                all(
                    value is None
                    for value in item["external_support_required_by_dimension"].values()
                )
            )

    def test_blind_csv_round_trip_shape_and_empty_annotations(self) -> None:
        csv_path = ARTIFACTS / "dev_human_ground_truth_blind_v1.csv"
        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 25)
        forbidden = {
            "ai_severity",
            "q1",
            "q2",
            "ai_notes",
            "risk_level",
            "control_output",
            "evidence_state",
            "final_route",
            "trajectory",
        }
        self.assertFalse(forbidden.intersection(rows[0]))
        annotation_columns = [
            name
            for name in rows[0]
            if name.startswith("human_")
            or name.startswith("external_support_required_")
            or name == "terminology_evidence_verdict"
            or name == "candidate_translation"
        ]
        self.assertTrue(
            all(row[column] == "" for row in rows for column in annotation_columns)
        )

    def test_candidate_prompt_hash_and_no_generated_candidate(self) -> None:
        metadata = self.candidate_protocol["prompt"]
        prompt_path = ROOT / metadata["path"]
        digest = hashlib.sha256(prompt_path.read_bytes()).hexdigest()
        self.assertEqual(digest, metadata["sha256"])
        self.assertEqual(
            self.candidate_protocol["provider"], "OPEN_EVAL_DECISION"
        )
        self.assertEqual(self.candidate_protocol["model"], "OPEN_EVAL_DECISION")
        self.assertFalse(self.candidate_protocol["execution_authorized"])
        self.assertEqual(self.candidate_protocol["calls_executed"], 0)


if __name__ == "__main__":
    unittest.main()
