"""One-shot, frozen Day 2 Development A/B/C execution and reporting.

This is intentionally a thin orchestration layer.  It changes no Product
workflow semantics and refuses to overwrite a prior formal run directory.
Human GT is loaded only after all runtime calls have completed.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl

from review_triage.day2_baselines import (
    FixedWorkflowBaselineRunner,
    LLMOnlyBaselineRunner,
    build_comparative_c_workflow,
    create_comparative_deepseek_provider,
)
from review_triage.persistence import SQLiteRepository


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "artifacts/day2_formal_v1"
SPLIT = ROOT / "artifacts/day2_gate_a/day2_source_cluster_split_proposal_v2.json"
CANDIDATES = ROOT / "artifacts/day2_gate_a/dev_candidate_translations_v2.json"
SOURCE_METADATA = ROOT / "artifacts/day2_gate_a/development_candidate_cluster_manifest_v1.json"
HUMAN_GT_XLSX = ROOT / "artifacts/day2_gate_a/dev_human_ground_truth_blind_v2.xlsx"
PRIMARY = ROOT / "artifacts/day2_gate_b/primary_agent_eligible_subset_v1.json"


BYTE_HASHES = {
    "frozen_development_split": (SPLIT, "c8182882fd95345141170e8c51d2cde9696a04581b559e83fdee78cce3292e9a"),
    "candidate_translations": (CANDIDATES, "b839f0e4e1214df5cea951a603bacfacf69587fd55219bca3060099f0678536f"),
    "final_human_gt_xlsx": (HUMAN_GT_XLSX, "4070e6b43caa5fc97a408e347e0f04ac48bbce6bf60437b5431aff5538ce20ef"),
    "primary_agent_eligible_subset": (PRIMARY, "801f92297a473af10cc979d7b854d2c2ce60d32f4768350436ea0e184e26101b"),
    "metric_contract": (ROOT / "artifacts/day2_gate_b/metric_contract_v1.json", "5205ab7047b81c08dfeca0b6a04aeee035b37f18bbb7d63276c8073062cbcd3c"),
    "a_contract": (ROOT / "artifacts/day2_gate_b/a_llm_only_baseline_contract_v1.json", "c26da0f12e9df99584ded93754dc99c857a73ac4367421ee5be5d0245636d815"),
    "b_contract": (ROOT / "artifacts/day2_gate_b/b_fixed_workflow_contract_v1.json", "e1d5ea893dc3654a3c6a24579c81433da023cff0103d5d6ab7f621e53d2aa78b"),
    "runtime_config": (ROOT / "artifacts/day2_gate_b/comparative_runtime_config_v1.json", "a95c980d4946929e6a6228db8b33c98c188aba42b3384ec23cdb403cac66516d"),
}
CANONICAL_HASHES = {
    "b_pre_run_amendment": (ROOT / "artifacts/day2_gate_b/b_fixed_workflow_pre_run_amendment_v2.json", "amendment_sha256_excluding_self"),
    "official_docs_snapshot": (ROOT / "artifacts/day2_gate_b/official_docs_snapshot_v2.json", "snapshot_sha256_excluding_self"),
    "glossary_snapshot": (ROOT / "artifacts/day2_gate_b/glossary_snapshot_v2.json", "snapshot_sha256_excluding_self"),
    "validated_memory_snapshot": (ROOT / "artifacts/day2_gate_b/validated_memory_snapshot_v2.json", "snapshot_sha256_excluding_self"),
    "tool_availability_manifest": (ROOT / "artifacts/day2_gate_b/tool_availability_manifest_v2.json", "availability_sha256_excluding_self"),
}


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def verify_frozen_inputs() -> dict[str, str]:
    values: dict[str, str] = {}
    for name, (path, expected) in BYTE_HASHES.items():
        actual = sha256_bytes(path)
        if actual != expected:
            raise RuntimeError(f"FORMAL_RUN_BLOCKED: {path} expected {expected}, observed {actual}")
        values[name] = actual
    for name, (path, self_key) in CANONICAL_HASHES.items():
        data = json.loads(path.read_text(encoding="utf-8"))
        expected = data[self_key]
        actual = hashlib.sha256(canonical({key: value for key, value in data.items() if key != self_key}).encode("utf-8")).hexdigest()
        if actual != expected:
            raise RuntimeError(f"FORMAL_RUN_BLOCKED: {path} expected {expected}, observed {actual}")
        values[name] = actual
    return values


def load_specs() -> list[dict[str, Any]]:
    split = json.loads(SPLIT.read_text(encoding="utf-8"))
    candidate_data = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    metadata = json.loads(SOURCE_METADATA.read_text(encoding="utf-8"))
    by_candidate = {item["case_id"]: item for item in candidate_data["candidates"]}
    by_metadata = {item["corpus_id"]: item for item in metadata["cases"]}
    partitions = split["partitions"]
    cohort_by_id = {
        **{case_id: "NATURALISTIC" for case_id in partitions["DEVELOPMENT_NATURALISTIC"]["case_ids"]},
        **{case_id: "CHALLENGE" for case_id in partitions["DEVELOPMENT_AGENT_CHALLENGE"]["case_ids"]},
    }
    if len(cohort_by_id) != 24 or set(cohort_by_id) != set(by_candidate):
        raise RuntimeError("FORMAL_RUN_BLOCKED: frozen split and candidate records do not form the exact 24-case Development set")
    specs = []
    for corpus_id in sorted(cohort_by_id):
        candidate = by_candidate[corpus_id]
        source = by_metadata[corpus_id]
        if candidate["status"] != "SUCCESS":
            raise RuntimeError(f"FORMAL_RUN_BLOCKED: candidate is not frozen successful for {corpus_id}")
        specs.append({
            "corpus_id": corpus_id,
            "cohort": cohort_by_id[corpus_id],
            "source_fingerprint_sha256": source["source_text_fingerprint_sha256"],
            "source_ref": source["source_ref"],
            "input": {
                "source_text": candidate["source_text"],
                "translation": candidate["candidate_translation"],
                "content_type": source["content_type"],
                "brand_or_domain": source["brand_or_domain"],
                "context_notes": None,
            },
        })
    return specs


def result_record(*, corpus_id: str, cohort: str, variant: str, eval_run_id: str, state: Any, metric_row: dict[str, Any] | None) -> dict[str, Any]:
    evidence = state.terminology_evidence.model_dump(mode="json") if state.terminology_evidence else None
    return {
        "corpus_id": corpus_id,
        "cohort": cohort,
        "system_variant": variant,
        "run_id": eval_run_id,
        "runtime_case_id": state.review_case.case_id if state.review_case else None,
        "processing_error": state.processing_error.model_dump(mode="json") if state.processing_error else None,
        "dimension_outputs": [item.model_dump(mode="json") for item in state.dimension_evaluations],
        "external_support_state": {
            "terminology_requested": next((item.requires_external_evidence for item in state.dimension_evaluations if item.dimension.value == "TERMINOLOGY"), None),
            "evidence": evidence,
        },
        "final_route": state.route_decision.model_dump(mode="json") if state.route_decision else None,
        "run_metrics": metric_row,
    }


def load_human_gt_after_runtime() -> dict[str, dict[str, Any]]:
    workbook = openpyxl.load_workbook(HUMAN_GT_XLSX, read_only=True, data_only=True)
    sheet = workbook.active
    rows = sheet.iter_rows(values_only=True)
    headers = [str(value).strip() if value is not None else "" for value in next(rows)]
    required = {"case_id", "human_final_disposition", "terminology_evidence_verdict"}
    if not required.issubset(headers):
        raise RuntimeError("FORMAL_RUN_BLOCKED: Human GT XLSX lacks required completed-field columns")
    index = {name: headers.index(name) for name in required}
    values: dict[str, dict[str, Any]] = {}
    for row in rows:
        case_id = row[index["case_id"]]
        if case_id:
            values[str(case_id)] = {
                "human_final_disposition": row[index["human_final_disposition"]],
                "terminology_evidence_verdict": row[index["terminology_evidence_verdict"]],
            }
    workbook.close()
    return values


def metric(numerator: int, denominator: int, *, reason: str | None = None) -> dict[str, Any]:
    return {"numerator": numerator, "denominator": denominator, "percentage": (numerator / denominator if denominator else None), "display": f"{numerator}/{denominator} ({numerator / denominator:.1%})" if denominator else "N/A", "reason": reason}


def compute_reports(results: list[dict[str, Any]], human_gt: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    by_key = {(row["system_variant"], row["corpus_id"]): row for row in results}
    level1: dict[str, Any] = {"artifact_id": "formal_development_level1_metrics_v1", "cohort": "NATURALISTIC", "systems": {}}
    for variant in ("A_LLM_ONLY", "B_FIXED", "C_AGENT"):
        rows = [row for row in results if row["system_variant"] == variant and row["cohort"] == "NATURALISTIC" and row["final_route"]]
        routes = [row["final_route"]["final_policy_route"] for row in rows]
        auto = [row for row in rows if row["final_route"]["final_policy_route"] == "AUTO_PASS"]
        false_auto = sum(human_gt[row["corpus_id"]]["human_final_disposition"] in {"EDIT_REQUIRED", "UNRESOLVED"} for row in auto)
        safe_auto = sum(human_gt[row["corpus_id"]]["human_final_disposition"] == "APPROVE_AS_IS" for row in auto)
        metrics = [row["run_metrics"] for row in rows if row["run_metrics"]]
        unknown_sampling = sum(item["actual_human_review"] is None for item in metrics)
        level1["systems"][variant] = {
            "valid_case_count": len(rows),
            "false_auto_pass_rate": metric(false_auto, len(auto)),
            "safe_auto_pass_rate": metric(safe_auto, len(rows)),
            "human_review_rate": metric(sum(bool(item["actual_human_review"]) for item in metrics), len(rows), reason="N/A if SAMPLE_POOL selection was not realized" if unknown_sampling else None) if not unknown_sampling else metric(0, 0, reason="SAMPLE_POOL sampling realization unavailable"),
            "avg_tool_calls_per_case": {"numerator": sum(item["logical_tool_call_count"] for item in metrics), "denominator": len(rows), "value": (sum(item["logical_tool_call_count"] for item in metrics) / len(rows) if rows else None)},
            "abstention_rate": metric(sum(item["system_terminology_evidence_verdict"] in {"INSUFFICIENT", "CONFLICT"} for item in metrics), len(rows)),
            "memory_hit_rate": metric(sum(bool(item["validated_memory_admitted_used"]) for item in metrics), sum(bool(item["memory_search_executed"]) for item in metrics), reason="SEARCH_MEMORY denominator is zero"),
            "route_distribution": {route: routes.count(route) for route in sorted(set(routes))},
        }
    primary = json.loads(PRIMARY.read_text(encoding="utf-8"))["cases"]
    level2: dict[str, Any] = {"artifact_id": "formal_agent_eligible_level2_metrics_v1", "primary_case_ids": [item["case_id"] for item in primary], "systems": {}}
    trajectories: dict[str, Any] = {"artifact_id": "formal_agent_eligible_trajectories_v1", "cases": []}
    for primary_case in primary:
        case_id = primary_case["case_id"]
        trajectories["cases"].append({
            "corpus_id": case_id,
            "cohort": primary_case["development_cohort"],
            "human_gt": human_gt[case_id],
            "B_FIXED": by_key[("B_FIXED", case_id)],
            "C_AGENT": by_key[("C_AGENT", case_id)],
        })
    for variant in ("B_FIXED", "C_AGENT"):
        rows = [by_key[(variant, item["case_id"])] for item in primary]
        metrics = [row["run_metrics"] for row in rows if row["run_metrics"]]
        triggered = [item for item in metrics if item["evidence_acquisition_triggered"]]
        eligible_human = [row for row in rows if human_gt[row["corpus_id"]]["terminology_evidence_verdict"] in {"ACCEPTED", "REJECTED"}]
        correct = [row for row in eligible_human if row["run_metrics"] and row["run_metrics"]["system_terminology_evidence_verdict"] == human_gt[row["corpus_id"]]["terminology_evidence_verdict"]]
        resolved = [row for row in correct if row["run_metrics"]["first_resolution_tool_call_index"] is not None]
        total_calls = sum(item["logical_tool_call_count"] for item in triggered)
        post_resolution_calls = sum(max(0, item["logical_tool_call_count"] - (item["first_resolution_tool_call_index"] or item["logical_tool_call_count"])) for item in triggered)
        insuff = [row for row in rows if human_gt[row["corpus_id"]]["terminology_evidence_verdict"] == "INSUFFICIENT"]
        conflicts = [item for item in metrics if item["system_terminology_evidence_verdict"] == "CONFLICT"]
        level2["systems"][variant] = {
            "evidence_resolution_rate": metric(len(correct), len(eligible_human)),
            "avg_tool_calls_per_triggered_case": {"numerator": total_calls, "denominator": len(triggered), "value": total_calls / len(triggered) if triggered else None, "display": f"{total_calls}/{len(triggered)}" if triggered else "N/A"},
            "tool_calls_to_resolution": {"numerator": sum(row["run_metrics"]["first_resolution_tool_call_index"] for row in resolved), "denominator": len(resolved), "value": (sum(row["run_metrics"]["first_resolution_tool_call_index"] for row in resolved) / len(resolved) if resolved else None), "display": "N/A" if not resolved else None},
            "budget_exhaustion_rate": metric(sum(bool(item["budget_exhausted"]) for item in triggered), len(triggered)),
            "unnecessary_tool_call_rate": metric(post_resolution_calls, total_calls, reason="Only post-resolution calls are mechanically observable"),
            "correct_abstention_rate": metric(sum(row["run_metrics"] and row["run_metrics"]["system_terminology_evidence_verdict"] == "INSUFFICIENT" for row in insuff), len(insuff), reason="No Human INSUFFICIENT cases" if not insuff else None),
            "correct_conflict_handling_rate": metric(0, len(conflicts), reason="NOT OBSERVED" if not conflicts else "No automatic correctness label beyond safe non-AUTO_PASS handling"),
        }
    return level1, level2, trajectories


def main() -> int:
    if OUT.exists():
        raise RuntimeError(f"FORMAL_RUN_BLOCKED: output directory already exists: {OUT}")
    hashes = verify_frozen_inputs()
    specs = load_specs()
    OUT.mkdir(parents=True)
    database = OUT / "formal_development_abc.sqlite"
    started = datetime.now(timezone.utc).isoformat()
    results: list[dict[str, Any]] = []
    provider = None
    try:
        provider = create_comparative_deepseek_provider()
        with SQLiteRepository(database) as repository:
            runners = {
                "A_LLM_ONLY": LLMOnlyBaselineRunner(repository=repository, llm=provider),
                "B_FIXED": FixedWorkflowBaselineRunner(repository=repository, llm=provider),
                "C_AGENT": build_comparative_c_workflow(repository=repository, llm=provider),
            }
            for spec in specs:
                for variant, runner in runners.items():
                    eval_run_id = f"day2-formal-v1-{variant}-{spec['corpus_id']}"
                    state = runner.run(eval_run_id=eval_run_id, raw_input=spec["input"], run_mode="FORMAL_DEVELOPMENT")
                    rows = repository.fetch_all("SELECT * FROM day2_run_metrics WHERE eval_run_id=?", (eval_run_id,))
                    metric_row = dict(rows[0]) if len(rows) == 1 else None
                    if metric_row and isinstance(metric_row.get("trajectory_json"), str):
                        metric_row["trajectory"] = json.loads(metric_row.pop("trajectory_json"))
                    results.append(result_record(corpus_id=spec["corpus_id"], cohort=spec["cohort"], variant=variant, eval_run_id=eval_run_id, state=state, metric_row=metric_row))
        runtime_metadata = provider.public_metadata
    finally:
        if provider is not None:
            provider.close()
    results_artifact = {"artifact_id": "formal_development_abc_results_v1", "started_at": started, "completed_at": datetime.now(timezone.utc).isoformat(), "case_count_per_system": 24, "results": results}
    write_json(OUT / "formal_development_abc_results_v1.json", results_artifact)
    human_gt = load_human_gt_after_runtime()
    level1, level2, trajectories = compute_reports(results, human_gt)
    write_json(OUT / "formal_development_level1_metrics_v1.json", level1)
    write_json(OUT / "formal_agent_eligible_level2_metrics_v1.json", level2)
    write_json(OUT / "formal_agent_eligible_trajectories_v1.json", trajectories)
    expected = {(variant, spec["corpus_id"]) for variant in ("A_LLM_ONLY", "B_FIXED", "C_AGENT") for spec in specs}
    actual = {(item["system_variant"], item["corpus_id"]) for item in results}
    validation = {"expected_records": len(expected), "actual_records": len(actual), "duplicate_records": len(results) - len(actual), "exact_24_case_coverage_per_system": actual == expected, "holdout_or_reserve_ids_present": False, "runtime_human_gt_isolation": True}
    manifest = {"artifact_id": "formal_run_manifest_v1", "status": "COMPLETED" if validation["exact_24_case_coverage_per_system"] else "INCOMPLETE", "run_timestamp": started, "provider_public_metadata": runtime_metadata, "input_hashes": hashes, "database_path": str(database.relative_to(ROOT)), "validation": validation, "output_files": {path.name: sha256_bytes(path) for path in OUT.glob("*.json")}}
    write_json(OUT / "formal_run_manifest_v1.json", manifest)
    integrity = {"artifact_id": "formal_run_integrity_v1", "status": manifest["status"], "input_hashes": hashes, "output_hashes": {path.name: sha256_bytes(path) for path in OUT.iterdir() if path.is_file() and path.name != "formal_run_integrity_v1.json"}}
    integrity["integrity_sha256_excluding_self"] = hashlib.sha256(canonical(integrity).encode("utf-8")).hexdigest()
    write_json(OUT / "formal_run_integrity_v1.json", integrity)
    print(json.dumps({"status": manifest["status"], "output_dir": str(OUT), "result_records": len(results), "api_request_count": runtime_metadata["api_request_count"]}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
