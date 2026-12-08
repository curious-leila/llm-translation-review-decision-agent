"""Runnable Day 2 A/B baselines; no batch-evaluation entry point is provided."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from review_triage.day2_instrumentation import build_day2_run_metrics
from review_triage.errors import LLMProcessingError
from review_triage.evidence import EvidenceActionSelector
from review_triage.evidence_tools import ControlledEvidenceTools
from review_triage.llm import StructuredLLM, _provider_failure_code, parse_strict_output
from review_triage.nodes import node_00_normalize, node_04_reliability, node_05_aggregate
from review_triage.persistence import SQLiteRepository
from review_triage.prompts import RenderedStructuredPrompt
from review_triage.providers.deepseek import DeepSeekConfig, DeepSeekProvider
from review_triage.schemas import (
    AccuracyDetails,
    AudienceDetails,
    Dimension,
    DimensionEvaluation,
    EvidenceAction,
    EvidenceCandidate,
    EvidenceStatus,
    LocaleDetails,
    ProcessingErrorResult,
    ProcessingStatus,
    ReviewCaseInput,
    RiskLevel,
    RiskResult,
    RouteDecision,
    Severity,
    TerminologyDetails,
    TerminologyEvidenceState,
    WorkflowState,
)
from review_triage.workflow import ReviewTriageWorkflow, SharedPreEvidenceState


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_CONFIG_PATH = PROJECT_ROOT / "artifacts/day2_gate_b/comparative_runtime_config_v1.json"
EVIDENCE_SNAPSHOT_PATH = PROJECT_ROOT / "artifacts/day2_gate_b/shared_evidence_environment_v2.json"
TOOL_AVAILABILITY_PATH = PROJECT_ROOT / "artifacts/day2_gate_b/tool_availability_manifest_v2.json"
A_PROMPT_PATH = PROJECT_ROOT / "prompts/day2_baselines/prompt_a_llm_only_judge_v2.md"
A_PROMPT_VERSION = "day2_a_llm_only_judge_v2"


class _StrictOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _RiskOutput(_StrictOutput):
    risk_level: RiskLevel
    risk_factors: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    missing_context_fields: list[str] = Field(default_factory=list)
    clarification_question: str | None = None

    @model_validator(mode="after")
    def validate_context(self) -> "_RiskOutput":
        insufficient = self.risk_level == RiskLevel.INSUFFICIENT_CONTEXT
        if insufficient and (not self.missing_context_fields or not self.clarification_question):
            raise ValueError("INSUFFICIENT_CONTEXT requires recovery fields")
        if not insufficient and (self.missing_context_fields or self.clarification_question):
            raise ValueError("recovery fields require INSUFFICIENT_CONTEXT")
        return self


class _DimensionOutput(_StrictOutput):
    severity: Severity
    q1: str = Field(min_length=1)
    q2: str = Field(min_length=1)
    notes: str = Field(min_length=1)
    model_reported_sources: list[str] = Field(default_factory=list)


class _TerminologyOutput(_DimensionOutput):
    term_type: str | None = None
    requires_external_evidence: bool
    term_candidate: str | None = None
    evidence_need: str | None = None
    normative_claim: bool = False


class _AccuracyOutput(_DimensionOutput):
    adjacent_correction: str | bool | None = None
    boundary_risk: str | bool | None = None
    unresolved_external_support: bool


class _LocaleOutput(_DimensionOutput):
    locale_element: str | None = None
    boundary_risk: str | bool | None = None
    unresolved_external_support: bool


class _AudienceOutput(_DimensionOutput):
    audience_element: str | None = None
    unresolved_external_support: bool


class ASingleJudgeOutput(_StrictOutput):
    case_risk: _RiskOutput
    terminology: _TerminologyOutput
    accuracy: _AccuracyOutput
    locale: _LocaleOutput
    audience: _AudienceOutput


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def load_comparative_runtime_config() -> dict[str, Any]:
    """Read the frozen non-secret config and verify its self-excluding hash."""

    data = json.loads(RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
    declared = data.pop("config_sha256_excluding_self")
    actual = _sha256_text(_canonical_json(data))
    if declared != actual:
        raise ValueError("comparative runtime config hash mismatch")
    data["config_sha256_excluding_self"] = declared
    return data


def create_comparative_deepseek_provider(*, env_file: str | Path | None = ".env") -> DeepSeekProvider:
    """Create a provider only when its non-secret effective config matches v1.

    The API key remains inside ``DeepSeekConfig`` and is not returned, logged,
    or persisted by this function.
    """

    frozen = load_comparative_runtime_config()
    effective = DeepSeekConfig.from_env(env_file=env_file)
    expected = {
        "provider_name": frozen["provider"],
        "model": frozen["model"],
        "base_url": frozen["base_url"],
        "timeout_seconds": frozen["timeout_policy"]["timeout_seconds"],
        "max_retries": frozen["retry_backoff_policy"]["max_retries"],
        "retry_backoff_seconds": frozen["retry_backoff_policy"]["retry_backoff_seconds"],
        "max_tokens": frozen["request"]["max_tokens"],
    }
    actual = effective.public_metadata()
    mismatches = {
        key: {"expected": value, "actual": actual.get(key)}
        for key, value in expected.items()
        if actual.get(key) != value
    }
    if mismatches:
        raise ValueError(f"comparative runtime config mismatch: {mismatches}")
    return DeepSeekProvider(effective)


def load_shared_evidence_tools() -> ControlledEvidenceTools:
    """Build controlled tools from the frozen, hash-checked shared snapshot."""

    data = json.loads(EVIDENCE_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    declared = data.pop("snapshot_sha256_excluding_self")
    actual = _sha256_text(_canonical_json(data))
    if declared != actual:
        raise ValueError("evaluation evidence snapshot hash mismatch")
    resources = data["resources"]
    for resource in resources.values():
        if resource["canonical_sha256"] != _sha256_text(_canonical_json(resource["candidates"])):
            raise ValueError("evaluation evidence resource hash mismatch")
    component_payload_fields = {
        "official_docs": "runtime_candidates",
        "glossary": "candidates",
        "validated_memory": "candidates",
    }
    for resource_name, payload_field in component_payload_fields.items():
        component = data["component_artifacts"][resource_name]
        component_path = PROJECT_ROOT / component["path"]
        component_data = json.loads(component_path.read_text(encoding="utf-8"))
        component_declared = component_data.get("snapshot_sha256_excluding_self")
        component_actual = _sha256_text(
            _canonical_json(
                {
                    key: value
                    for key, value in component_data.items()
                    if key != "snapshot_sha256_excluding_self"
                }
            )
        )
        if component_declared != component_actual or component_declared != component["snapshot_sha256_excluding_self"]:
            raise ValueError(f"{resource_name} component snapshot hash mismatch")
        component_candidates = component_data[payload_field]
        if _canonical_json(component_candidates) != _canonical_json(resources[resource_name]["candidates"]):
            raise ValueError(f"{resource_name} component does not match shared environment")
    return ControlledEvidenceTools(
        official_docs=[EvidenceCandidate.model_validate(item) for item in resources["official_docs"]["candidates"]],
        glossary=[EvidenceCandidate.model_validate(item) for item in resources["glossary"]["candidates"]],
        case_memory=[EvidenceCandidate.model_validate(item) for item in resources["validated_memory"]["candidates"]],
    )


def load_frozen_available_evidence_actions() -> tuple[EvidenceAction, ...]:
    """Return only non-empty B/C stores from the hash-checked v2 manifest."""

    # Reuse the full environment validation instead of trusting an availability
    # declaration by itself.
    load_shared_evidence_tools()
    data = json.loads(TOOL_AVAILABILITY_PATH.read_text(encoding="utf-8"))
    declared = data.pop("availability_sha256_excluding_self")
    actual = _sha256_text(_canonical_json(data))
    if declared != actual:
        raise ValueError("tool availability manifest hash mismatch")
    environment = json.loads(EVIDENCE_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    environment_hash = environment.get("snapshot_sha256_excluding_self")
    if data["shared_evidence_environment_sha256"] != environment_hash:
        raise ValueError("tool availability does not bind the shared evidence environment")

    mapping = {
        "official_docs": EvidenceAction.SEARCH_OFFICIAL_DOCS,
        "glossary": EvidenceAction.SEARCH_GLOSSARY,
        "validated_memory": EvidenceAction.SEARCH_MEMORY,
    }
    actions: list[EvidenceAction] = []
    for resource_name, action in mapping.items():
        available = data["resources"][resource_name]["available"]
        nonempty = bool(environment["resources"][resource_name]["candidates"])
        if available != nonempty:
            raise ValueError(f"tool availability disagrees with {resource_name} snapshot")
        if available:
            actions.append(action)
    return tuple(actions)


def _normalize_key(value: str | None) -> str:
    return " ".join((value or "").split())


@dataclass(frozen=True)
class FixedEvidenceQueryPlan:
    official_q1: str
    glossary_key: str
    memory_key: str
    official_q2: str
    source_terminology_key: str
    candidate_terminology_key: str

    def by_slot(self) -> tuple[tuple[EvidenceAction, str], ...]:
        return (
            (EvidenceAction.SEARCH_OFFICIAL_DOCS, self.official_q1),
            (EvidenceAction.SEARCH_GLOSSARY, self.glossary_key),
            (EvidenceAction.SEARCH_MEMORY, self.memory_key),
            (EvidenceAction.SEARCH_OFFICIAL_DOCS, self.official_q2),
        )


def build_fixed_evidence_query_plan(state: TerminologyEvidenceState) -> FixedEvidenceQueryPlan:
    """Precompute B's four queries from immutable pre-evidence fields only.

    The Control classifier already supplies ``term_candidate``.  No structured
    target-term span exists, so the smallest non-intelligent adapter uses the
    exact frozen candidate translation as its candidate terminology key.
    """

    source_key = _normalize_key(state.term_candidate)
    candidate_key = _normalize_key(state.translation_text)
    brand = _normalize_key(state.brand_or_domain)
    locale = _normalize_key(state.target_locale)
    if not source_key or not candidate_key:
        raise ValueError("B fixed plan requires term_candidate and translation_text")

    def combine(*values: str) -> str:
        return " ".join(value for value in values if value)

    return FixedEvidenceQueryPlan(
        official_q1=combine(brand, source_key, locale),
        glossary_key=source_key,
        memory_key=combine(brand, source_key, candidate_key),
        official_q2=combine(brand, source_key, candidate_key, locale),
        source_terminology_key=source_key,
        candidate_terminology_key=candidate_key,
    )


class FixedEvidenceActionSelector(EvidenceActionSelector):
    """B-only selector: fixed plan; feedback may stop, never replan."""

    workflow_mode = "FIXED"
    model_version = "deterministic-b-fixed-workflow-v1"
    prompt_version = "b_fixed_evidence_sequence_v1"

    def __init__(self) -> None:
        self._plans: dict[str, FixedEvidenceQueryPlan] = {}

    def select_action(self, state: TerminologyEvidenceState):
        from review_triage.evidence import _is_sufficient, action_input_state
        from review_triage.schemas import EvidenceActionDecision

        plan = self._plans.setdefault(state.case_id, build_fixed_evidence_query_plan(state))
        snapshot = action_input_state(state)
        snapshot["baseline_id"] = "B_FIXED"
        snapshot["precomputed_query_plan"] = {
            "official_q1": plan.official_q1,
            "glossary_key": plan.glossary_key,
            "memory_key": plan.memory_key,
            "official_q2": plan.official_q2,
        }
        if _is_sufficient(state):
            action = EvidenceAction.STOP_SUFFICIENT
            query = None
            reason = "Shared deterministic sufficiency guardrail satisfied."
        else:
            available_slots = tuple(
                slot for slot in plan.by_slot() if slot[0] in state.available_actions
            )
            if state.tool_call_count >= state.max_tool_calls:
                action = EvidenceAction.ABSTAIN
                query = None
                reason = "Fixed logical-call budget reached without sufficient evidence."
            elif state.tool_call_count >= len(available_slots):
                action = EvidenceAction.ABSTAIN
                query = None
                reason = "All precomputed slots for frozen available tools were exhausted."
            else:
                action, query = available_slots[state.tool_call_count]
                reason = f"Precomputed fixed workflow available slot {state.tool_call_count + 1}."
        return EvidenceActionDecision(
            action=action,
            reason=reason,
            query=query,
            based_on_tool_call_count=state.tool_call_count,
            input_state=snapshot,
            model_version=self.model_version,
            prompt_version=self.prompt_version,
        )


def _render_a_prompt(payload: Mapping[str, Any]) -> RenderedStructuredPrompt:
    raw = A_PROMPT_PATH.read_bytes()
    text = raw.decode("utf-8")
    try:
        system, user_template = text.split("---\n## USER PROMPT\n", maxsplit=1)
    except ValueError as error:
        raise ValueError("A prompt has no USER PROMPT section") from error
    system = system.removeprefix("## SYSTEM PROMPT\n").strip()
    return RenderedStructuredPrompt(
        prompt_version=A_PROMPT_VERSION,
        prompt_path="prompts/day2_baselines/prompt_a_llm_only_judge_v2.md",
        prompt_hash=hashlib.sha256(raw).hexdigest(),
        system_prompt=system,
        user_prompt=user_template.format(
            baseline_input_json=json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, indent=2)
        ).strip(),
    )


class LLMOnlyBaselineRunner:
    """A: exactly one structured LLM call plus deterministic shared routing."""

    baseline_id = "A_LLM_ONLY"

    def __init__(self, *, repository: SQLiteRepository, llm: StructuredLLM) -> None:
        self.repository = repository
        self.llm = llm

    def run(self, *, eval_run_id: str, raw_input: ReviewCaseInput | dict[str, Any], run_mode: str = "DEVELOPMENT") -> WorkflowState:
        self.repository.start_eval_run(eval_run_id, run_mode)
        case = node_00_normalize(raw_input)
        self.repository.save_review_case(eval_run_id, case)
        self.repository.log_node(eval_run_id=eval_run_id, case_id=case.case_id, node_name="BASELINE-A-00", input_state=raw_input, output_state=case, decision_reason="Validated shared pre-evidence input.", reason_code=case.processing_status.value, policy_version=case.reliability_policy_id)
        if case.processing_status == ProcessingStatus.OUT_OF_SCOPE:
            self.repository.finish_eval_run(eval_run_id, status="OUT_OF_SCOPE")
            return WorkflowState(eval_run_id=eval_run_id, review_case=case)
        payload = {
            "source_text": case.source_text,
            "candidate_translation": case.translation,
            "content_type": case.content_type.value,
            "brand_or_domain": case.brand_or_domain,
            "context_notes": case.context_notes,
            "source_language": case.source_language,
            "target_locale": case.target_locale,
        }
        prompt = _render_a_prompt(payload)
        try:
            raw = self.llm.invoke_structured(prompt_version=A_PROMPT_VERSION, payload=payload, output_schema=ASingleJudgeOutput, prompt=prompt)
            parsed = parse_strict_output(raw, ASingleJudgeOutput, node_name="BASELINE-A-01")
            result = self._complete_success(eval_run_id, case, parsed, prompt)
            self.repository.finish_eval_run(eval_run_id, status="ROUTED")
            return result
        except Exception as error:
            return self._fail_closed(eval_run_id, case, raw_input, error)

    def _complete_success(self, eval_run_id: str, case, output: ASingleJudgeOutput, prompt: RenderedStructuredPrompt) -> WorkflowState:
        risk = RiskResult(case_id=case.case_id, **output.case_risk.model_dump(), model_version=self.llm.model_version, prompt_version=prompt.prompt_version, prompt_path=prompt.prompt_path, prompt_hash=prompt.prompt_hash)
        self.repository.save_risk_result(risk)
        evaluations = self._evaluations(case.case_id, output, prompt)
        self.repository.save_dimension_evaluations(evaluations)
        terminology = next(item for item in evaluations if item.dimension == Dimension.TERMINOLOGY)
        evidence = None
        if terminology.requires_external_evidence:
            details = terminology.dimension_specific
            assert isinstance(details, TerminologyDetails)
            evidence = TerminologyEvidenceState(case_id=case.case_id, term_candidate=details.term_candidate or "", evidence_need=details.evidence_need or "", normative_claim=details.normative_claim, brand_or_domain=case.brand_or_domain, target_locale=case.target_locale, context_notes=case.context_notes, source_text=case.source_text, translation_text=case.translation, evidence_status=EvidenceStatus.INSUFFICIENT, stop_action=EvidenceAction.ABSTAIN, stop_reason="A_NO_EXTERNAL_EVIDENCE_FAIL_CLOSED")
            self.repository.save_terminology_evidence(evidence)
        decisions = node_04_reliability(case_id=case.case_id, case_risk=risk.risk_level, evaluations=evaluations, reliability_policy_id=case.reliability_policy_id, terminology_evidence=evidence)
        route = node_05_aggregate(case_id=case.case_id, evaluations=evaluations, reliability_decisions=decisions)
        self.repository.save_reliability_decisions(decisions)
        self.repository.save_route_decision(route)
        case.processing_status = ProcessingStatus.ROUTED
        self.repository.update_case_status(case.case_id, case.processing_status.value)
        self.repository.log_node(eval_run_id=eval_run_id, case_id=case.case_id, node_name="BASELINE-A-01", input_state=case, output_state={"risk": risk, "evaluations": evaluations}, decision_reason="One structured LLM-only judgment completed; no tools used.", reason_code="A_SINGLE_LOGICAL_JUDGMENT", policy_version="a_llm_only_baseline_contract_v1", model_version=self.llm.model_version, prompt_version=prompt.prompt_version, prompt_path=prompt.prompt_path, prompt_hash=prompt.prompt_hash)
        self.repository.log_node(eval_run_id=eval_run_id, case_id=case.case_id, node_name="BASELINE-A-ROUTE", input_state={"risk": risk, "evaluations": evaluations, "evidence": evidence}, output_state=route, decision_reason="Shared Reliability and maximum-intervention routing applied.", reason_code=route.route_reason_codes, policy_version=route.aggregation_rule_version)
        self.repository.save_day2_run_metrics(build_day2_run_metrics(baseline_id=self.baseline_id, eval_run_id=eval_run_id, case_id=case.case_id, route=route, evaluations=evaluations, evidence=evidence))
        return WorkflowState(eval_run_id=eval_run_id, review_case=case, risk_result=risk, dimension_evaluations=evaluations, terminology_evidence=evidence, reliability_decisions=decisions, route_decision=route)

    def _evaluations(self, case_id: str, output: ASingleJudgeOutput, prompt: RenderedStructuredPrompt) -> list[DimensionEvaluation]:
        metadata = {"model_version": self.llm.model_version, "prompt_version": prompt.prompt_version, "prompt_path": prompt.prompt_path, "prompt_hash": prompt.prompt_hash}
        return [
            DimensionEvaluation(case_id=case_id, dimension=Dimension.TERMINOLOGY, severity=output.terminology.severity, q1=output.terminology.q1, q2=output.terminology.q2, notes=output.terminology.notes, model_reported_sources=output.terminology.model_reported_sources, dimension_specific=TerminologyDetails(term_type=output.terminology.term_type, term_candidate=output.terminology.term_candidate, evidence_need=output.terminology.evidence_need, normative_claim=output.terminology.normative_claim), requires_external_evidence=output.terminology.requires_external_evidence, unresolved_external_support=False, **metadata),
            DimensionEvaluation(case_id=case_id, dimension=Dimension.ACCURACY, severity=output.accuracy.severity, q1=output.accuracy.q1, q2=output.accuracy.q2, notes=output.accuracy.notes, model_reported_sources=output.accuracy.model_reported_sources, dimension_specific=AccuracyDetails(adjacent_correction=output.accuracy.adjacent_correction, boundary_risk=output.accuracy.boundary_risk), requires_external_evidence=False, unresolved_external_support=output.accuracy.unresolved_external_support, **metadata),
            DimensionEvaluation(case_id=case_id, dimension=Dimension.LOCALE, severity=output.locale.severity, q1=output.locale.q1, q2=output.locale.q2, notes=output.locale.notes, model_reported_sources=output.locale.model_reported_sources, dimension_specific=LocaleDetails(locale_element=output.locale.locale_element, boundary_risk=output.locale.boundary_risk), requires_external_evidence=False, unresolved_external_support=output.locale.unresolved_external_support, **metadata),
            DimensionEvaluation(case_id=case_id, dimension=Dimension.AUDIENCE, severity=output.audience.severity, q1=output.audience.q1, q2=output.audience.q2, notes=output.audience.notes, model_reported_sources=output.audience.model_reported_sources, dimension_specific=AudienceDetails(audience_element=output.audience.audience_element), requires_external_evidence=False, unresolved_external_support=output.audience.unresolved_external_support, **metadata),
        ]

    def _fail_closed(self, eval_run_id: str, case, raw_input: Any, error: Exception) -> WorkflowState:
        processing_error = ProcessingErrorResult(case_id=case.case_id, node_name="BASELINE-A-01", error_code=_provider_failure_code(error), error_message=str(error))
        route = RouteDecision(case_id=case.case_id, final_policy_route="HUMAN_REQUIRED", triggering_dimensions=[], blocking_dimensions=[], sample_audit_dimensions=[], route_reason_codes=["A_TECHNICAL_FAILURE_FAIL_CLOSED"])
        case.processing_status = ProcessingStatus.ROUTED
        self.repository.update_case_status(case.case_id, case.processing_status.value)
        self.repository.save_route_decision(route)
        self.repository.log_node(eval_run_id=eval_run_id, case_id=case.case_id, node_name="BASELINE-A-01", input_state={"run_mode": "A"}, output_state=processing_error, decision_reason="Provider/schema failure failed closed to Human review.", reason_code=processing_error.error_code)
        self.repository.save_day2_run_metrics(build_day2_run_metrics(baseline_id=self.baseline_id, eval_run_id=eval_run_id, case_id=case.case_id, route=route, evaluations=[], evidence=None))
        self.repository.finish_eval_run(eval_run_id, status="ROUTED", error=processing_error)
        return WorkflowState(eval_run_id=eval_run_id, review_case=case, route_decision=route, processing_error=processing_error)


class FixedWorkflowBaselineRunner:
    """B entry point: reuse C workflow with only the selector replaced."""

    baseline_id = "B_FIXED"

    def __init__(self, *, repository: SQLiteRepository, llm: StructuredLLM) -> None:
        self.workflow = ReviewTriageWorkflow(repository=repository, llm=llm, evidence_selector=FixedEvidenceActionSelector(), evidence_tools=load_shared_evidence_tools(), max_tool_calls=4, available_evidence_actions=load_frozen_available_evidence_actions(), baseline_id=self.baseline_id)

    def run(self, *, eval_run_id: str, raw_input: ReviewCaseInput | dict[str, Any], run_mode: str = "DEVELOPMENT") -> WorkflowState:
        return self.workflow.run(eval_run_id=eval_run_id, raw_input=raw_input, run_mode=run_mode)

    def run_from_shared_pre_evidence(self, *, eval_run_id: str, shared: SharedPreEvidenceState, run_mode: str = "DEVELOPMENT") -> WorkflowState:
        return self.workflow.run_from_shared_pre_evidence(eval_run_id=eval_run_id, shared=shared, run_mode=run_mode)


def build_comparative_c_workflow(*, repository: SQLiteRepository, llm: StructuredLLM) -> ReviewTriageWorkflow:
    """C factory ensuring it consumes the same frozen shared snapshot as B."""

    return ReviewTriageWorkflow(repository=repository, llm=llm, evidence_tools=load_shared_evidence_tools(), max_tool_calls=4, available_evidence_actions=load_frozen_available_evidence_actions(), baseline_id="C_AGENT")


def build_shared_pre_evidence_workflow(*, repository: SQLiteRepository, llm: StructuredLLM) -> ReviewTriageWorkflow:
    """Factory for the once-per-case B/C pre-evidence evaluation only."""

    return ReviewTriageWorkflow(repository=repository, llm=llm, evidence_tools=load_shared_evidence_tools(), max_tool_calls=4, available_evidence_actions=load_frozen_available_evidence_actions(), baseline_id="BC_SHARED_PRE_EVIDENCE")
