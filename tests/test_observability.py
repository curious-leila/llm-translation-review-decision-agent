from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from devtools.observability.architecture import (
    export_architecture,
    runtime_graph_payload,
)
from devtools.observability.store import ReadOnlyAuditStore


REPO_ROOT = Path(__file__).resolve().parents[1]
DAY1_DATABASE = REPO_ROOT / "runtime" / "day1_engineering_real_cases_v1.sqlite3"


class RuntimeArchitectureExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.payload = runtime_graph_payload()

    def test_payload_is_the_real_compiled_node_and_edge_set(self) -> None:
        self.assertEqual(
            {item["id"] for item in self.payload["nodes"]},
            {
                "__start__",
                "node_00",
                "node_01",
                "node_02",
                "node_03",
                "node_04",
                "node_05",
                "__end__",
            },
        )
        edges = {
            (item["source"], item["target"], item["label"], item["conditional"])
            for item in self.payload["edges"]
        }
        self.assertIn(("node_02", "node_03", "evidence", True), edges)
        self.assertIn(("node_02", "node_04", "continue", True), edges)
        self.assertIn(("node_05", "__end__", None, False), edges)
        self.assertNotIn(("node_03", "node_03", None, False), edges)

    def test_export_writes_mermaid_svg_json_and_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = export_architecture(directory)
            self.assertEqual(set(paths), {"mermaid", "svg", "json", "mapping"})
            self.assertTrue(all(path.is_file() for path in paths.values()))
            mermaid = paths["mermaid"].read_text(encoding="utf-8")
            self.assertIn("__start__", mermaid)
            self.assertIn("__end__", mermaid)
            self.assertIn("node_02 -. &nbsp;evidence&nbsp; .-> node_03", mermaid)
            svg = paths["svg"].read_text(encoding="utf-8")
            self.assertIn("ReviewTriageWorkflow.graph.get_graph()", svg)
            self.assertIn("START", svg)
            self.assertIn("END", svg)


@unittest.skipUnless(DAY1_DATABASE.is_file(), "Frozen Day 1 runtime DB is absent")
class ReadOnlyInspectorStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = ReadOnlyAuditStore(DAY1_DATABASE)

    def _successful_attempt(self, corpus_id: str) -> dict[str, object]:
        return next(
            item
            for item in self.store.list_attempts()
            if item["corpus_id"] == corpus_id and item["status"] == "ROUTED"
        )

    def test_attempt_history_contains_three_successes_and_four_fail_closed_runs(self) -> None:
        attempts = self.store.list_attempts()
        self.assertEqual(len(attempts), 7)
        self.assertEqual(sum(item["status"] == "ROUTED" for item in attempts), 3)
        self.assertEqual(sum(item["status"] == "FAILED" for item in attempts), 4)
        self.assertEqual(
            {item["corpus_id"] for item in attempts},
            {"MKT-005", "UI-038", "CS-007"},
        )
        failed = [item for item in attempts if item["status"] == "FAILED"]
        self.assertTrue(all(item["error"]["safe_disposition"] == "STOP_PROCESSING" for item in failed))

    def test_mkt_agent_loop_is_reconstructed_from_sqlite(self) -> None:
        attempt = self._successful_attempt("MKT-005")
        loop = self.store.agent_loop(str(attempt["eval_run_id"]))
        self.assertTrue(loop["entered"])
        self.assertEqual(
            [step["action"] for step in loop["steps"]],
            [
                "SEARCH_OFFICIAL_DOCS",
                "SEARCH_MEMORY",
                "SEARCH_GLOSSARY",
                "SEARCH_OFFICIAL_DOCS",
                "ABSTAIN",
            ],
        )
        self.assertEqual(
            [step["result_status"] for step in loop["steps"][:-1]],
            ["MISS", "MISS", "MISS", "MISS"],
        )
        self.assertEqual(loop["terminal"]["evidence_status"], "INSUFFICIENT")

    def test_non_agent_cases_report_not_entered(self) -> None:
        for corpus_id in ("UI-038", "CS-007"):
            attempt = self._successful_attempt(corpus_id)
            loop = self.store.agent_loop(str(attempt["eval_run_id"]))
            self.assertFalse(loop["entered"])
            self.assertIn("requires_external_evidence", loop["reason"])

    def test_final_route_and_reasons_are_read_from_audit(self) -> None:
        attempt = self._successful_attempt("MKT-005")
        final = self.store.final_decision(str(attempt["eval_run_id"]))
        self.assertEqual(final["route"]["final_policy_route"], "HUMAN_REQUIRED")
        self.assertEqual(
            final["route"]["route_reason_codes"], ["TERMINOLOGY_HUMAN_VERIFY"]
        )

    def test_store_cannot_write_and_queries_do_not_change_database_bytes(self) -> None:
        before = hashlib.sha256(DAY1_DATABASE.read_bytes()).hexdigest()
        self.store.list_attempts()
        with self.assertRaises(Exception):
            with self.store._connect() as connection:
                connection.execute("CREATE TABLE forbidden_observability_write (id INTEGER)")
        after = hashlib.sha256(DAY1_DATABASE.read_bytes()).hexdigest()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
