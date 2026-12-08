from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from review_triage.persistence import SQLiteRepository


class PersistenceSchemaTests(unittest.TestCase):
    def test_required_tables_exist_and_foreign_keys_are_clean(self) -> None:
        repository = SQLiteRepository(":memory:")
        try:
            actual = {
                row["name"]
                for row in repository.fetch_all(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            required = {
                "review_cases",
                "risk_results",
                "dimension_evaluations",
                "tool_calls",
                "verified_evidence",
                "reliability_decisions",
                "routing_decisions",
                "sampling_decisions",
                "human_feedback",
                "case_memory",
                "eval_runs",
            }
            audit_support = {
                "node_audit_logs",
                "evidence_action_decisions",
                "evidence_assessments",
                "terminology_evidence_runs",
                "memory_conflicts",
            }
            self.assertTrue(required.issubset(actual))
            self.assertTrue(audit_support.issubset(actual))
            self.assertEqual(repository.fetch_all("PRAGMA foreign_key_check"), [])
        finally:
            repository.close()

    def test_existing_local_database_gets_additive_prompt_metadata_migration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite3"
            connection = sqlite3.connect(path)
            try:
                connection.executescript(
                    """
                    CREATE TABLE dimension_evaluations (id INTEGER PRIMARY KEY);
                    CREATE TABLE node_audit_logs (audit_id INTEGER PRIMARY KEY);
                    CREATE TABLE risk_results (id INTEGER PRIMARY KEY);
                    CREATE TABLE evidence_action_decisions (id INTEGER PRIMARY KEY);
                    """
                )
            finally:
                connection.close()

            repository = SQLiteRepository(path)
            try:
                dimensions = {
                    row["name"]
                    for row in repository.fetch_all(
                        "PRAGMA table_info(dimension_evaluations)"
                    )
                }
                audit = {
                    row["name"]
                    for row in repository.fetch_all("PRAGMA table_info(node_audit_logs)")
                }
                risk = {
                    row["name"]
                    for row in repository.fetch_all("PRAGMA table_info(risk_results)")
                }
                evidence_actions = {
                    row["name"]
                    for row in repository.fetch_all(
                        "PRAGMA table_info(evidence_action_decisions)"
                    )
                }
                self.assertTrue({"prompt_path", "prompt_hash"}.issubset(dimensions))
                self.assertTrue({"prompt_path", "prompt_hash"}.issubset(audit))
                self.assertTrue({"prompt_path", "prompt_hash"}.issubset(risk))
                self.assertTrue(
                    {"prompt_path", "prompt_hash"}.issubset(evidence_actions)
                )
            finally:
                repository.close()


if __name__ == "__main__":
    unittest.main()
