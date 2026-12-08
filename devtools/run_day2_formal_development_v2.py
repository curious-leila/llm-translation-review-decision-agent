"""One-shot Day 2 v2 Development runner with shared B/C pre-evidence state."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from run_day2_formal_development import (
    ROOT, canonical, compute_reports, load_human_gt_after_runtime, load_specs,
    result_record, sha256_bytes, verify_frozen_inputs, write_json,
)
from review_triage.day2_baselines import (
    FixedWorkflowBaselineRunner, LLMOnlyBaselineRunner,
    build_comparative_c_workflow, build_shared_pre_evidence_workflow,
    create_comparative_deepseek_provider,
)
from review_triage.persistence import SQLiteRepository
from review_triage.sampling import node_06_sample_batch
from review_triage.nodes import node_00_normalize
from review_triage.day2_instrumentation import build_day2_run_metrics
from review_triage.schemas import ProcessingErrorResult, ProcessingStatus, RouteDecision, WorkflowState


OUT = ROOT / "artifacts/day2_formal_v2"


def shared_failure_closed(*, repository: SQLiteRepository, spec: dict[str, Any], variant: str, run_id: str, error: Exception) -> WorkflowState:
    """Materialize the same shared-pre-evidence failure for both B and C."""
    repository.start_eval_run(run_id, "FORMAL_DEVELOPMENT_V3")
    case = node_00_normalize(spec["input"])
    repository.save_review_case(run_id, case)
    processing_error = ProcessingErrorResult(
        case_id=case.case_id, node_name="SHARED_PRE_EVIDENCE",
        error_code="SHARED_PRE_EVIDENCE_FAILURE", error_message=str(error),
    )
    route = RouteDecision(case_id=case.case_id, final_policy_route="HUMAN_REQUIRED",
        triggering_dimensions=[], blocking_dimensions=[], sample_audit_dimensions=[],
        route_reason_codes=["SHARED_PRE_EVIDENCE_FAILURE"])
    case.processing_status = ProcessingStatus.ROUTED
    repository.update_case_status(case.case_id, case.processing_status.value)
    repository.save_route_decision(route)
    repository.log_node(eval_run_id=run_id, case_id=case.case_id, node_name="SHARED_PRE_EVIDENCE",
        input_state={"source_case_id": spec["corpus_id"]}, output_state=processing_error,
        decision_reason="Shared pre-evidence failure failed closed; batch continues.",
        reason_code="SHARED_PRE_EVIDENCE_FAILURE", stop_reason="SHARED_PRE_EVIDENCE_FAILURE")
    repository.save_day2_run_metrics(build_day2_run_metrics(
        baseline_id=variant, eval_run_id=run_id, case_id=case.case_id, route=route,
        evaluations=[], evidence=None))
    repository.finish_eval_run(run_id, status="FAILED", error=processing_error)
    return WorkflowState(eval_run_id=run_id, review_case=case, route_decision=route, processing_error=processing_error)


def refreshed_metric(repository: SQLiteRepository, run_id: str) -> dict[str, Any] | None:
    rows = repository.fetch_all("SELECT * FROM day2_run_metrics WHERE eval_run_id=?", (run_id,))
    if len(rows) != 1:
        return None
    value = dict(rows[0])
    value["trajectory"] = json.loads(value.pop("trajectory_json"))
    return value


def main() -> int:
    if OUT.exists():
        raise RuntimeError(f"FORMAL_RUN_BLOCKED: output directory already exists: {OUT}")
    input_hashes = verify_frozen_inputs()
    specs = load_specs()
    OUT.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    records: list[tuple[dict[str, Any], str, Any]] = []
    shared_records: list[dict[str, Any]] = []
    provider = create_comparative_deepseek_provider()
    try:
        with SQLiteRepository(OUT / "formal_development_abc.sqlite") as repository:
            a = LLMOnlyBaselineRunner(repository=repository, llm=provider)
            b = FixedWorkflowBaselineRunner(repository=repository, llm=provider)
            c = build_comparative_c_workflow(repository=repository, llm=provider)
            pre = build_shared_pre_evidence_workflow(repository=repository, llm=provider)
            for spec in specs:
                case_id = spec["corpus_id"]
                a_id = f"day2-formal-v2-A_LLM_ONLY-{case_id}"
                a_state = a.run(eval_run_id=a_id, raw_input=spec["input"], run_mode="FORMAL_DEVELOPMENT_V2")
                records.append((spec, "A_LLM_ONLY", a_state))
                try:
                    shared = pre.prepare_shared_pre_evidence(
                        eval_run_id=f"day2-formal-v2-SHARED-{case_id}", raw_input=spec["input"], run_mode="FORMAL_DEVELOPMENT_V2"
                    )
                except Exception as error:
                    shared_records.append({"corpus_id": case_id, "shared_pre_evidence_status": "FAILED_CLOSED", "error": str(error)})
                    b_state = shared_failure_closed(repository=repository, spec=spec, variant="B_FIXED", run_id=f"day2-formal-v2-B_FIXED-{case_id}", error=error)
                    c_state = shared_failure_closed(repository=repository, spec=spec, variant="C_AGENT", run_id=f"day2-formal-v2-C_AGENT-{case_id}", error=error)
                else:
                    shared_records.append({"corpus_id": case_id, "shared_pre_evidence_status": "READY", "state_hash": shared.state_hash})
                    b_state = b.run_from_shared_pre_evidence(
                        eval_run_id=f"day2-formal-v2-B_FIXED-{case_id}", shared=shared, run_mode="FORMAL_DEVELOPMENT_V2"
                    )
                    c_state = c.run_from_shared_pre_evidence(
                        eval_run_id=f"day2-formal-v2-C_AGENT-{case_id}", shared=shared, run_mode="FORMAL_DEVELOPMENT_V2"
                    )
                records.extend(((spec, "B_FIXED", b_state), (spec, "C_AGENT", c_state)))

            for variant in ("A_LLM_ONLY", "B_FIXED", "C_AGENT"):
                complete = [state for _, value, state in records if value == variant and state.route_decision]
                batch = node_06_sample_batch(
                    eval_run_id=f"day2-formal-v2-sampling-{variant}",
                    route_decisions=[state.route_decision for state in complete],
                )
                repository.save_sampling_batch(batch)
                repository.realize_day2_sampling(
                    eval_run_id=f"day2-formal-v2-{variant}-", selected_case_ids=set(batch.selected_case_ids)
                )

            results = []
            for spec, variant, state in records:
                run_id = f"day2-formal-v2-{variant}-{spec['corpus_id']}"
                results.append(result_record(
                    corpus_id=spec["corpus_id"], cohort=spec["cohort"], variant=variant,
                    eval_run_id=run_id, state=state, metric_row=refreshed_metric(repository, run_id),
                ))
        metadata = provider.public_metadata
    finally:
        provider.close()

    write_json(OUT / "shared_pre_evidence_states_v1.json", {
        "artifact_id": "day2_v2_shared_pre_evidence_states_v1", "states": shared_records,
    })
    write_json(OUT / "formal_development_abc_results_v2.json", {
        "artifact_id": "formal_development_abc_results_v2", "started_at": started,
        "completed_at": datetime.now(timezone.utc).isoformat(), "results": results,
    })
    human_gt = load_human_gt_after_runtime()
    level1, level2, trajectories = compute_reports(results, human_gt)
    level1["artifact_id"] = "formal_development_level1_metrics_v2"
    level2["artifact_id"] = "formal_agent_eligible_level2_metrics_v2"
    trajectories["artifact_id"] = "formal_agent_eligible_trajectories_v2"
    write_json(OUT / "formal_development_level1_metrics_v2.json", level1)
    write_json(OUT / "formal_agent_eligible_level2_metrics_v2.json", level2)
    write_json(OUT / "formal_agent_eligible_trajectories_v2.json", trajectories)
    expected = {(variant, spec["corpus_id"]) for variant in ("A_LLM_ONLY", "B_FIXED", "C_AGENT") for spec in specs}
    actual = {(row["system_variant"], row["corpus_id"]) for row in results}
    manifest = {
        "artifact_id": "formal_run_manifest_v2", "status": "COMPLETED" if actual == expected else "INCOMPLETE",
        "run_timestamp": started, "provider_public_metadata": metadata, "input_hashes": input_hashes,
        "shared_pre_evidence_contract": "day2_v2_shared_pre_evidence_v1",
        "validation": {"expected_records": len(expected), "actual_records": len(actual), "duplicate_records": len(results)-len(actual), "exact_24_case_coverage_per_system": actual == expected, "holdout_or_reserve_ids_present": False, "runtime_human_gt_isolation": True},
    }
    manifest["output_files"] = {p.name: sha256_bytes(p) for p in OUT.glob("*.json")}
    write_json(OUT / "formal_run_manifest_v2.json", manifest)
    integrity = {"artifact_id": "formal_run_integrity_v2", "status": manifest["status"], "input_hashes": input_hashes, "output_hashes": {p.name: sha256_bytes(p) for p in OUT.iterdir() if p.is_file() and p.name != "formal_run_integrity_v2.json"}}
    integrity["integrity_sha256_excluding_self"] = hashlib.sha256(canonical(integrity).encode("utf-8")).hexdigest()
    write_json(OUT / "formal_run_integrity_v2.json", integrity)
    print(json.dumps({"status": manifest["status"], "records": len(results), "api_request_count": metadata["api_request_count"]}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
