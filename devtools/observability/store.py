"""Strictly read-only access to the frozen Day 1 SQLite audit database."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any


ATTEMPT_PATTERN = re.compile(r"^[^:]+:(?P<corpus_id>[^:]+):attempt-(?P<attempt>\d+)$")
SECRET_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "client_secret",
    "password",
    "secret",
}
PROMPT_CONTENT_KEYS = {"prompt", "rendered_prompt", "system_prompt", "user_prompt"}

NODE_OWNERS: dict[str, str] = {
    "NODE-00": "RULE",
    "NODE-01": "SINGLE_LLM",
    "NODE-02": "SINGLE_LLM",
    "NODE-03": "AGENT",
    "NODE-04": "RULE",
    "NODE-05": "RULE",
    "NODE-06": "RULE",
    "NODE-07": "HUMAN",
    "NODE-08": "RULE",
    "WORKFLOW": "RULE",
}


def node_owner(node_name: str) -> str:
    for prefix, owner in NODE_OWNERS.items():
        if node_name.startswith(prefix):
            return owner
    return "RULE"


def _parse_json(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _sanitize(value: Any) -> Any:
    """Remove secret-like keys and full prompt bodies before any UI response."""

    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, child in value.items():
            normalized = str(key).lower()
            if normalized in SECRET_KEYS or normalized in PROMPT_CONTENT_KEYS:
                result[str(key)] = "[REDACTED]"
            else:
                result[str(key)] = _sanitize(child)
        return result
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    return value


def _summary(value: Any, *, limit: int = 260) -> str:
    """Create a deterministic display excerpt without business inference."""

    value = _sanitize(_parse_json(value))
    if isinstance(value, dict):
        priority = (
            "processing_status",
            "risk_level",
            "dimension",
            "severity",
            "action",
            "evidence_status",
            "verification_route",
            "final_policy_route",
            "terminal_status",
            "result",
            "case_risk",
            "content_type",
            "source_text",
        )
        selected = {key: value[key] for key in priority if key in value}
        if not selected:
            selected = dict(list(value.items())[:3])
        rendered = json.dumps(selected, ensure_ascii=False, default=str)
    else:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
    return rendered if len(rendered) <= limit else rendered[: limit - 1] + "…"


class ReadOnlyAuditStore:
    """Queries only an immutable SQLite URI; it never imports the write repository."""

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path).resolve()
        if not self.database_path.is_file():
            raise FileNotFoundError(f"Day 1 audit database not found: {self.database_path}")

    def _connect(self) -> sqlite3.Connection:
        uri_path = self.database_path.as_posix()
        connection = sqlite3.connect(
            f"file:{uri_path}?mode=ro&immutable=1",
            uri=True,
            timeout=2.0,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        return connection

    def _fetch_all(
        self, query: str, parameters: tuple[Any, ...] = ()
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(query, parameters)]

    def _fetch_one(
        self, query: str, parameters: tuple[Any, ...] = ()
    ) -> dict[str, Any] | None:
        rows = self._fetch_all(query, parameters)
        return rows[0] if rows else None

    def list_attempts(self) -> list[dict[str, Any]]:
        rows = self._fetch_all(
            """
            SELECT
                run.eval_run_id, run.run_mode, run.status, run.started_at,
                run.completed_at, run.error_json, review.case_id,
                review.processing_status
            FROM eval_runs AS run
            LEFT JOIN review_cases AS review
                ON review.eval_run_id = run.eval_run_id
            ORDER BY run.started_at
            """
        )
        attempts: list[dict[str, Any]] = []
        for row in rows:
            match = ATTEMPT_PATTERN.match(row["eval_run_id"])
            if match is None:
                continue
            error = _sanitize(_parse_json(row.pop("error_json")))
            attempts.append(
                {
                    **row,
                    "corpus_id": match.group("corpus_id"),
                    "attempt_number": int(match.group("attempt")),
                    "error": error,
                }
            )
        return attempts

    def _validated_attempt(self, eval_run_id: str) -> dict[str, Any]:
        attempt = next(
            (
                item
                for item in self.list_attempts()
                if item["eval_run_id"] == eval_run_id
            ),
            None,
        )
        if attempt is None:
            raise KeyError("Unknown Day 1 eval_run_id")
        return attempt

    def run_trace(self, eval_run_id: str) -> dict[str, Any]:
        attempt = self._validated_attempt(eval_run_id)
        rows = self._fetch_all(
            """
            SELECT * FROM node_audit_logs
            WHERE eval_run_id = ?
            ORDER BY timestamp, audit_id
            """,
            (eval_run_id,),
        )
        trace: list[dict[str, Any]] = []
        for row in rows:
            input_state = _sanitize(_parse_json(row.pop("input_state_json")))
            output_state = _sanitize(_parse_json(row.pop("output_state_json")))
            provider = None
            if isinstance(output_state, dict):
                provider_state = output_state.get("provider")
                if isinstance(provider_state, dict):
                    provider = provider_state.get("provider_name")
            trace.append(
                {
                    **row,
                    "owner": node_owner(row["node_name"]),
                    "key_input_summary": _summary(input_state),
                    "key_output_summary": _summary(output_state),
                    "input_state": input_state,
                    "output_state": output_state,
                    "reason_code": _sanitize(_parse_json(row.get("reason_code"))),
                    "provider": provider,
                }
            )
        return {"attempt": attempt, "trace": trace}

    def agent_loop(self, eval_run_id: str) -> dict[str, Any]:
        attempt = self._validated_attempt(eval_run_id)
        case_id = attempt.get("case_id")
        if not case_id:
            return {
                "entered": False,
                "reason": attempt.get("error") or "No ReviewCase row exists for this attempt.",
                "steps": [],
            }

        decisions = self._fetch_all(
            """
            SELECT
                decision.sequence_number, decision.action,
                decision.reason AS action_reason, decision.query,
                decision.based_on_tool_call_count,
                decision.input_state_json, decision.model_version,
                decision.prompt_version, decision.created_at,
                call.tool_name, call.result_status, call.result_summary,
                call.decision_reason AS tool_decision_reason
            FROM evidence_action_decisions AS decision
            LEFT JOIN tool_calls AS call
                ON call.action_decision_id = decision.action_decision_id
            WHERE decision.case_id = ?
            ORDER BY decision.sequence_number
            """,
            (case_id,),
        )
        if not decisions:
            error = attempt.get("error")
            if error:
                reason: Any = error
            else:
                terminology = self._fetch_one(
                    """
                    SELECT requires_external_evidence, unresolved_external_support,
                           notes, dimension_specific_json
                    FROM dimension_evaluations
                    WHERE case_id = ? AND dimension = 'TERMINOLOGY'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (case_id,),
                )
                reason = (
                    _sanitize(
                        {
                            "requires_external_evidence": terminology[
                                "requires_external_evidence"
                            ],
                            "unresolved_external_support": terminology[
                                "unresolved_external_support"
                            ],
                            "recorded_notes": terminology["notes"],
                        }
                    )
                    if terminology
                    else "No NODE-03 action decisions are stored for this attempt."
                )
            return {"entered": False, "reason": reason, "steps": []}

        terminal = self._fetch_one(
            "SELECT * FROM terminology_evidence_runs WHERE case_id = ?",
            (case_id,),
        )
        terminal = _sanitize(terminal) if terminal else None
        steps: list[dict[str, Any]] = []
        for index, decision in enumerate(decisions):
            current_state = _sanitize(_parse_json(decision.pop("input_state_json")))
            next_action = (
                decisions[index + 1]["action"] if index + 1 < len(decisions) else None
            )
            steps.append(
                {
                    **decision,
                    "current_state": current_state,
                    "evidence_status": (
                        current_state.get("evidence_status")
                        if isinstance(current_state, dict)
                        else None
                    ),
                    "tool_call_count": decision["based_on_tool_call_count"],
                    "next_action": next_action,
                    "stop_reason": (
                        terminal.get("stop_reason")
                        if terminal and decision["action"] in {"ABSTAIN", "STOP_SUFFICIENT"}
                        else None
                    ),
                }
            )
        return {"entered": True, "steps": steps, "terminal": terminal}

    def final_decision(self, eval_run_id: str) -> dict[str, Any]:
        attempt = self._validated_attempt(eval_run_id)
        case_id = attempt.get("case_id")
        if not case_id:
            return {"attempt": attempt, "error": attempt.get("error")}

        risk = self._fetch_one(
            "SELECT * FROM risk_results WHERE case_id = ? ORDER BY created_at DESC LIMIT 1",
            (case_id,),
        )
        dimensions = self._fetch_all(
            """
            SELECT dimension, severity, q1, q2, notes,
                   requires_external_evidence, unresolved_external_support,
                   model_version, prompt_version, created_at
            FROM dimension_evaluations
            WHERE case_id = ?
            ORDER BY created_at, dimension
            """,
            (case_id,),
        )
        control_audit = self._fetch_one(
            """
            SELECT output_state_json, decision_reason, reason_code, model_version,
                   prompt_version, timestamp
            FROM node_audit_logs
            WHERE eval_run_id = ? AND node_name = 'NODE-02-POST-EVAL-CONTROL'
            ORDER BY audit_id DESC LIMIT 1
            """,
            (eval_run_id,),
        )
        if control_audit:
            control_audit["output_state"] = _sanitize(
                _parse_json(control_audit.pop("output_state_json"))
            )
        reliability = self._fetch_all(
            """
            SELECT dimension, case_risk, policy_cell, severity_support,
                   verification_route, policy_reason, reliability_policy_id,
                   policy_source, override_reason, created_at
            FROM reliability_decisions
            WHERE case_id = ? ORDER BY id
            """,
            (case_id,),
        )
        route = self._fetch_one(
            "SELECT * FROM routing_decisions WHERE case_id = ?",
            (case_id,),
        )
        if route:
            for key in (
                "triggering_dimensions_json",
                "blocking_dimensions_json",
                "sample_audit_dimensions_json",
                "route_reason_codes_json",
            ):
                route[key.removesuffix("_json")] = _sanitize(
                    _parse_json(route.pop(key))
                )
            node_05 = self._fetch_one(
                """
                SELECT decision_reason, reason_code, policy_version, timestamp
                FROM node_audit_logs
                WHERE eval_run_id = ? AND node_name = 'NODE-05'
                ORDER BY audit_id DESC LIMIT 1
                """,
                (eval_run_id,),
            )
            route["recorded_node_05_audit"] = _sanitize(
                {
                    **(node_05 or {}),
                    "reason_code": _parse_json((node_05 or {}).get("reason_code")),
                }
            )

        return _sanitize(
            {
                "attempt": attempt,
                "risk": risk,
                "dimensions": dimensions,
                "control": control_audit,
                "reliability": reliability,
                "route": route,
                "error": attempt.get("error"),
            }
        )

    def run_view(self, eval_run_id: str) -> dict[str, Any]:
        return {
            "run_trace": self.run_trace(eval_run_id),
            "agent_loop": self.agent_loop(eval_run_id),
            "final_decision": self.final_decision(eval_run_id),
        }
