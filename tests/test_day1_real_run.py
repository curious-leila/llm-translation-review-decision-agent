from __future__ import annotations

import unittest

from review_triage.day1_real_run import (
    CountingStructuredLLM,
    MANIFEST_ID,
    execute_case,
    load_manifest,
)
from review_triage.persistence import SQLiteRepository
from tests.helpers import FakeStructuredLLM


class Day1RealRunTests(unittest.TestCase):
    def test_manifest_is_isolated_and_maps_without_product_eval_fields(self) -> None:
        manifest, manifest_hash = load_manifest()
        self.assertEqual(manifest.manifest_id, MANIFEST_ID)
        self.assertTrue(manifest.engineering_only)
        self.assertTrue(manifest.exclude_from_development)
        self.assertTrue(manifest.exclude_from_holdout)
        self.assertEqual(len(manifest_hash), 64)
        mapped = manifest.cases[0].review_case_input().model_dump()
        self.assertNotIn("engineering_only", mapped)
        self.assertNotIn("exclude_from_development", mapped)
        self.assertNotIn("exclude_from_holdout", mapped)
        self.assertNotIn("corpus_id", mapped)

    def test_fake_provider_run_persists_isolation_and_call_count(self) -> None:
        manifest, manifest_hash = load_manifest()
        repository = SQLiteRepository(":memory:")
        llm = CountingStructuredLLM(FakeStructuredLLM())
        result = execute_case(
            repository=repository,
            manifest=manifest,
            manifest_hash=manifest_hash,
            corpus_id="MKT-005",
            llm=llm,
        )
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(result["logical_llm_call_count"], 6)
        self.assertIsNone(result["actual_api_request_count"])
        flags = repository.fetch_all(
            """
            SELECT engineering_only, exclude_from_development, exclude_from_holdout
            FROM engineering_run_manifests
            """
        )[0]
        self.assertEqual(tuple(flags), (1, 1, 1))
        self.assertTrue(result["sqlite_audit"]["complete_for_executed_path"])
        repository.close()


if __name__ == "__main__":
    unittest.main()
