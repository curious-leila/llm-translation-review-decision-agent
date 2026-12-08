"""Sequential Day 1 engineering-only real-case runner.

This module deliberately keeps corpus/run isolation metadata outside the
product ReviewCase schema. It never loads labels, expected routes, or an open
web evidence source.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from review_triage.evidence_tools import ControlledEvidenceTools
from review_triage.llm import StructuredLLM
from review_triage.persistence import SQLiteRepository
from review_triage.providers.deepseek import DeepSeekProvider
from review_triage.schemas import ContentType, ReviewCaseInput, WorkflowState
from review_triage.workflow import ReviewTriageWorkflow


MANIFEST_ID = "day1_engineering_real_cases_v1"
RUN_MODE = "DAY1_ENGINEERING_ONLY"
DEFAULT_MANIFEST_PATH = Path("fixtures/day1_engineering_real_cases_v1.json")
DEFAULT_DATABASE_PATH = Path("runtime/day1_engineering_real_cases_v1.sqlite3")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class _ManifestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class EngineeringCaseFixture(_ManifestModel):
    sequence_number: int = Field(ge=1)
    corpus_id: str = Field(min_length=1)
    content_type: ContentType
    source_text: str = Field(min_length=1)
    translation_text: str = Field(min_length=1)
    brand_or_domain: str | None = None
    context_notes: str | None = None

    def review_case_input(self) -> ReviewCaseInput:
        return ReviewCaseInput(
            source_text=self.source_text,
            translation=self.translation_text,
            content_type=self.content_type,
            brand_or_domain=self.brand_or_domain,
            context_notes=self.context_notes,
        )


class EngineeringRunManifest(_ManifestModel):
    manifest_id: str
    run_mode: str
    engineering_only: bool
    exclude_from_development: bool
    exclude_from_holdout: bool
    cases: list[EngineeringCaseFixture]

    @model_validator(mode="after")
    def validate_frozen_day1_scope(self) -> "EngineeringRunManifest":
        if self.manifest_id != MANIFEST_ID or self.run_mode != RUN_MODE:
            raise ValueError("unexpected Day 1 engineering manifest identity")
        if not (
            self.engineering_only
            and self.exclude_from_development
            and self.exclude_from_holdout
        ):
            raise ValueError("Day 1 corpus must be excluded from Dev and Holdout")
        if [item.sequence_number for item in self.cases] != list(
            range(1, len(self.cases) + 1)
        ):
            raise ValueError("Day 1 cases must have contiguous execution order")
        corpus_ids = [item.corpus_id for item in self.cases]
        if len(corpus_ids) != len(set(corpus_ids)):
            raise ValueError("Day 1 corpus_id values must be unique")
        if corpus_ids != ["MKT-005", "UI-038", "CS-007"]:
            raise ValueError("Day 1 engineering corpus order is frozen")
        return self


class CountingStructuredLLM:
    """Count logical real-model invocations without exposing Provider secrets."""

    def __init__(self, delegate: StructuredLLM) -> None:
        self.delegate = delegate
        self.logical_call_count = 0

    @property
    def model_version(self) -> str:
        return self.delegate.model_version

    @property
    def public_metadata(self) -> dict[str, Any]:
        metadata = getattr(self.delegate, "public_metadata", {})
        if callable(metadata):
            metadata = metadata()
        return dict(metadata) if isinstance(metadata, dict) else {}

    def invoke_structured(self, **kwargs: Any) -> str | Mapping[str, Any]:
        self.logical_call_count += 1
        return self.delegate.invoke_structured(**kwargs)


def load_manifest(path: str | Path = DEFAULT_MANIFEST_PATH) -> tuple[EngineeringRunManifest, str]:
    manifest_path = Path(path)
    raw = manifest_path.read_bytes()
    manifest = EngineeringRunManifest.model_validate_json(raw)
    return manifest, hashlib.sha256(raw).hexdigest()


def _initialize_engineering_tables(repository: SQLiteRepository) -> None:
    repository.connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS engineering_run_manifests (
            manifest_id TEXT PRIMARY KEY,
            manifest_hash TEXT NOT NULL,
            run_mode TEXT NOT NULL,
            engineering_only INTEGER NOT NULL,
            exclude_from_development INTEGER NOT NULL,
            exclude_from_holdout INTEGER NOT NULL,
            provider_name TEXT NOT NULL,
            configured_model TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT
        );

        CREATE TABLE IF NOT EXISTS engineering_manifest_cases (
            manifest_id TEXT NOT NULL,
            corpus_id TEXT NOT NULL,
            sequence_number INTEGER NOT NULL,
            exclude_from_development INTEGER NOT NULL,
            exclude_from_holdout INTEGER NOT NULL,
            PRIMARY KEY (manifest_id, corpus_id),
            UNIQUE (manifest_id, sequence_number)
        );

        CREATE TABLE IF NOT EXISTS engineering_case_runs (
            attempt_id TEXT PRIMARY KEY,
            manifest_id TEXT NOT NULL,
            corpus_id TEXT NOT NULL,
            sequence_number INTEGER NOT NULL,
            eval_run_id TEXT NOT NULL UNIQUE,
            case_id TEXT,
            status TEXT NOT NULL,
            workflow_status TEXT,
            logical_llm_call_count INTEGER NOT NULL,
            actual_api_request_count INTEGER,
            provider_name TEXT NOT NULL,
            configured_model TEXT NOT NULL,
            response_model TEXT,
            error_code TEXT,
            error_message TEXT,
            started_at TEXT NOT NULL,
            completed_at TEXT
        );
        """
    )
    columns = {
        row["name"]
        for row in repository.connection.execute(
            "PRAGMA table_info(engineering_case_runs)"
        )
    }
    if "actual_api_request_count" not in columns:
        repository.connection.execute(
            "ALTER TABLE engineering_case_runs ADD COLUMN actual_api_request_count INTEGER"
        )
    repository.connection.commit()


def _register_manifest(
    repository: SQLiteRepository,
    *,
    manifest: EngineeringRunManifest,
    manifest_hash: str,
    provider_metadata: Mapping[str, Any],
) -> None:
    existing = repository.fetch_all(
        "SELECT manifest_hash FROM engineering_run_manifests WHERE manifest_id=?",
        (manifest.manifest_id,),
    )
    if existing and existing[0]["manifest_hash"] != manifest_hash:
        raise ValueError("registered Day 1 manifest bytes do not match current artifact")
    with repository.connection:
        repository.connection.execute(
            """
            INSERT OR IGNORE INTO engineering_run_manifests (
                manifest_id, manifest_hash, run_mode, engineering_only,
                exclude_from_development, exclude_from_holdout, provider_name,
                configured_model, status, started_at, completed_at
            ) VALUES (?, ?, ?, 1, 1, 1, ?, ?, 'RUNNING', ?, NULL)
            """,
            (
                manifest.manifest_id,
                manifest_hash,
                manifest.run_mode,
                str(provider_metadata.get("provider_name", "unknown")),
                str(provider_metadata.get("model", "unknown")),
                _utc_iso(),
            ),
        )
        for item in manifest.cases:
            repository.connection.execute(
                """
                INSERT OR IGNORE INTO engineering_manifest_cases (
                    manifest_id, corpus_id, sequence_number,
                    exclude_from_development, exclude_from_holdout
                ) VALUES (?, ?, ?, 1, 1)
                """,
                (manifest.manifest_id, item.corpus_id, item.sequence_number),
            )


def _assert_prior_cases_complete(
    repository: SQLiteRepository,
    *,
    manifest: EngineeringRunManifest,
    selected: EngineeringCaseFixture,
) -> None:
    for prior in manifest.cases[: selected.sequence_number - 1]:
        rows = repository.fetch_all(
            """
            SELECT status FROM engineering_case_runs
            WHERE manifest_id=? AND corpus_id=?
            ORDER BY started_at DESC LIMIT 1
            """,
            (manifest.manifest_id, prior.corpus_id),
        )
        if not rows or rows[0]["status"] != "COMPLETED":
            raise RuntimeError(
                f"{prior.corpus_id} must complete before {selected.corpus_id}"
            )


def _next_attempt(
    repository: SQLiteRepository, manifest_id: str, corpus_id: str
) -> int:
    row = repository.fetch_all(
        "SELECT COUNT(*) AS count FROM engineering_case_runs WHERE manifest_id=? AND corpus_id=?",
        (manifest_id, corpus_id),
    )[0]
    return int(row["count"]) + 1


def _workflow_status(repository: SQLiteRepository, eval_run_id: str) -> str | None:
    rows = repository.fetch_all(
        "SELECT status FROM eval_runs WHERE eval_run_id=?", (eval_run_id,)
    )
    return str(rows[0]["status"]) if rows else None


def _audit_summary(
    repository: SQLiteRepository, result: WorkflowState
) -> dict[str, Any]:
    case_id = result.review_case.case_id if result.review_case else (
        result.processing_error.case_id if result.processing_error else None
    )
    if case_id is None:
        return {
            "case_id": False,
            "provider_model": False,
            "error_or_stop": result.processing_error is not None,
            "complete_for_executed_path": False,
        }
    llm_nodes = repository.fetch_all(
        """
        SELECT model_version, prompt_version, prompt_path, prompt_hash
        FROM node_audit_logs
        WHERE case_id=? AND model_version IS NOT NULL
        """,
        (case_id,),
    )
    risk_count = repository.fetch_all(
        "SELECT COUNT(*) AS count FROM risk_results WHERE case_id=?", (case_id,)
    )[0]["count"]
    dimension_count = repository.fetch_all(
        "SELECT COUNT(DISTINCT dimension) AS count FROM dimension_evaluations WHERE case_id=?",
        (case_id,),
    )[0]["count"]
    reliability_count = repository.fetch_all(
        "SELECT COUNT(*) AS count FROM reliability_decisions WHERE case_id=?",
        (case_id,),
    )[0]["count"]
    route_count = repository.fetch_all(
        "SELECT COUNT(*) AS count FROM routing_decisions WHERE case_id=?", (case_id,)
    )[0]["count"]
    full_path = result.route_decision is not None
    prompt_metadata = bool(llm_nodes) and all(
        row["model_version"]
        and row["prompt_version"]
        and row["prompt_path"]
        and row["prompt_hash"]
        for row in llm_nodes
    )
    error_or_stop = bool(
        result.processing_error
        or result.route_decision
        or (
            result.terminology_evidence
            and result.terminology_evidence.stop_reason
        )
        or (result.risk_result and result.risk_result.risk_level.value == "INSUFFICIENT_CONTEXT")
    )
    return {
        "case_id": True,
        "risk_output": risk_count == 1,
        "four_dimension_outputs": dimension_count == 4 if full_path else dimension_count == 0,
        "prompt_metadata": prompt_metadata,
        "post_eval_control": result.post_eval_control is not None if full_path else True,
        "node03_trace": (
            bool(result.terminology_evidence.action_history)
            if result.terminology_evidence
            else True
        ),
        "reliability_decisions": reliability_count == 4 if full_path else reliability_count == 0,
        "final_route": route_count == 1 if full_path else route_count == 0,
        "provider_model": prompt_metadata,
        "error_or_stop": error_or_stop,
        "complete_for_executed_path": (
            risk_count == 1
            and prompt_metadata
            and error_or_stop
            and (
                not full_path
                or (
                    dimension_count == 4
                    and result.post_eval_control is not None
                    and reliability_count == 4
                    and route_count == 1
                )
            )
        ),
    }


def execute_case(
    *,
    repository: SQLiteRepository,
    manifest: EngineeringRunManifest,
    manifest_hash: str,
    corpus_id: str,
    llm: CountingStructuredLLM,
) -> dict[str, Any]:
    selected = next((item for item in manifest.cases if item.corpus_id == corpus_id), None)
    if selected is None:
        raise ValueError(f"unknown engineering corpus_id: {corpus_id}")
    _initialize_engineering_tables(repository)
    _register_manifest(
        repository,
        manifest=manifest,
        manifest_hash=manifest_hash,
        provider_metadata=llm.public_metadata,
    )
    _assert_prior_cases_complete(repository, manifest=manifest, selected=selected)
    latest = repository.fetch_all(
        """
        SELECT status FROM engineering_case_runs
        WHERE manifest_id=? AND corpus_id=? ORDER BY started_at DESC LIMIT 1
        """,
        (manifest.manifest_id, corpus_id),
    )
    if latest and latest[0]["status"] == "COMPLETED":
        raise RuntimeError(f"{corpus_id} already has a completed Day 1 attempt")

    attempt = _next_attempt(repository, manifest.manifest_id, corpus_id)
    attempt_id = f"{manifest.manifest_id}:{corpus_id}:attempt-{attempt:03d}"
    eval_run_id = attempt_id
    started_at = _utc_iso()
    metadata = llm.public_metadata
    with repository.connection:
        repository.connection.execute(
            """
            INSERT INTO engineering_case_runs (
                attempt_id, manifest_id, corpus_id, sequence_number, eval_run_id,
                case_id, status, workflow_status, logical_llm_call_count,
                actual_api_request_count, provider_name, configured_model,
                response_model, error_code,
                error_message, started_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, NULL, 'RUNNING', NULL, 0, 0, ?, ?, NULL, NULL, NULL, ?, NULL)
            """,
            (
                attempt_id,
                manifest.manifest_id,
                corpus_id,
                selected.sequence_number,
                eval_run_id,
                str(metadata.get("provider_name", "unknown")),
                str(metadata.get("model", "unknown")),
                started_at,
            ),
        )

    result = ReviewTriageWorkflow(
        repository=repository,
        llm=llm,
        evidence_tools=ControlledEvidenceTools(),
    ).run(
        eval_run_id=eval_run_id,
        raw_input=selected.review_case_input(),
        run_mode=manifest.run_mode,
    )
    metadata = llm.public_metadata
    case_id = result.review_case.case_id if result.review_case else (
        result.processing_error.case_id if result.processing_error else None
    )
    status = "FAILED" if result.processing_error else "COMPLETED"
    with repository.connection:
        repository.connection.execute(
            """
            UPDATE engineering_case_runs SET
                case_id=?, status=?, workflow_status=?, logical_llm_call_count=?,
                actual_api_request_count=?, response_model=?, error_code=?,
                error_message=?, completed_at=?
            WHERE attempt_id=?
            """,
            (
                case_id,
                status,
                _workflow_status(repository, eval_run_id),
                llm.logical_call_count,
                metadata.get("api_request_count"),
                metadata.get("response_model"),
                result.processing_error.error_code if result.processing_error else None,
                result.processing_error.error_message if result.processing_error else None,
                _utc_iso(),
                attempt_id,
            ),
        )
        completed = repository.fetch_all(
            """
            SELECT COUNT(DISTINCT corpus_id) AS count FROM engineering_case_runs
            WHERE manifest_id=? AND status='COMPLETED'
            """,
            (manifest.manifest_id,),
        )[0]["count"]
        repository.connection.execute(
            """
            UPDATE engineering_run_manifests SET status=?, completed_at=?
            WHERE manifest_id=?
            """,
            (
                "COMPLETED" if completed == len(manifest.cases) else "RUNNING",
                _utc_iso() if completed == len(manifest.cases) else None,
                manifest.manifest_id,
            ),
        )

    return {
        "manifest_id": manifest.manifest_id,
        "corpus_id": corpus_id,
        "attempt_id": attempt_id,
        "eval_run_id": eval_run_id,
        "case_id": case_id,
        "status": status,
        "workflow_status": _workflow_status(repository, eval_run_id),
        "provider": metadata.get("provider_name"),
        "configured_model": metadata.get("model"),
        "response_model": metadata.get("response_model"),
        "logical_llm_call_count": llm.logical_call_count,
        "actual_api_request_count": metadata.get("api_request_count"),
        "risk": result.risk_result.model_dump(mode="json") if result.risk_result else None,
        "dimension_severities": {
            item.dimension.value: item.severity.value
            for item in result.dimension_evaluations
        },
        "control": (
            result.post_eval_control.model_dump(mode="json")
            if result.post_eval_control
            else None
        ),
        "agent_trajectory": (
            [
                {
                    "action": item.action.value,
                    "reason": item.reason,
                    "query": item.query,
                    "based_on_tool_call_count": item.based_on_tool_call_count,
                }
                for item in result.terminology_evidence.action_history
            ]
            if result.terminology_evidence
            else []
        ),
        "tool_calls": (
            [
                {
                    "sequence_number": item.sequence_number,
                    "tool_name": item.tool_name,
                    "result_status": item.result_status.value,
                    "result_summary": item.result_summary,
                }
                for item in result.terminology_evidence.tool_calls
            ]
            if result.terminology_evidence
            else []
        ),
        "evidence_status": (
            result.terminology_evidence.evidence_status.value
            if result.terminology_evidence and result.terminology_evidence.evidence_status
            else None
        ),
        "stop_reason": (
            result.terminology_evidence.stop_reason
            if result.terminology_evidence
            else None
        ),
        "final_route": (
            result.route_decision.final_policy_route.value
            if result.route_decision
            else None
        ),
        "route_reason_codes": (
            result.route_decision.route_reason_codes if result.route_decision else []
        ),
        "error": (
            result.processing_error.model_dump(mode="json")
            if result.processing_error
            else None
        ),
        "sqlite_audit": _audit_summary(repository, result),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus-id", required=True)
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--env-file", default=".env")
    arguments = parser.parse_args()
    manifest, manifest_hash = load_manifest(arguments.manifest)
    with SQLiteRepository(arguments.database) as repository:
        with DeepSeekProvider.from_env(env_file=arguments.env_file) as provider:
            result = execute_case(
                repository=repository,
                manifest=manifest,
                manifest_hash=manifest_hash,
                corpus_id=arguments.corpus_id,
                llm=CountingStructuredLLM(provider),
            )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 1 if result["status"] == "FAILED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
