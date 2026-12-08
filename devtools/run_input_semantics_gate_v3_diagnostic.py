"""Development-only C1(raw) vs C2(role-labeled) Gate v3 diagnostic.

The runner invokes only NODE-02 Post-Eval Control. It never enters NODE03,
Retrieval, Assessor, NODE04, or NODE05. Human GT is loaded only after every
Gate prediction for every repeat has completed.

The default command is a no-API dry run. ``--execute`` is deliberately
required before any DeepSeek request or artifact write can occur.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from devtools import run_evidence_need_gate_v3_diagnostic as gate_v3
from review_triage.day2_baselines import create_comparative_deepseek_provider
from review_triage.llm import invoke_post_eval_control_classifier
from review_triage.prompts import (
    POST_EVAL_CONTROL_V3_PROMPT_HASH as POST_EVAL_CONTROL_PROMPT_HASH,
    POST_EVAL_CONTROL_V3_PROMPT_VERSION as POST_EVAL_CONTROL_PROMPT_VERSION,
    PostEvalControlPromptLoader,
)


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = (
    ROOT
    / "artifacts/evidence_need_gate_v3"
    / "development_input_semantics_gate_v3_diagnostic_v1.json"
)

DEFAULT_REPEAT_COUNT = 3
VARIANTS = {
    "C1_RAW_V3": {
        "prompt_version": POST_EVAL_CONTROL_PROMPT_VERSION,
        "prompt_hash": POST_EVAL_CONTROL_PROMPT_HASH,
        "input_representation": "RAW_FROZEN_REVIEW_CASE",
    },
    "C2_ROLE_LABELED_V3": {
        "prompt_version": POST_EVAL_CONTROL_PROMPT_VERSION,
        "prompt_hash": POST_EVAL_CONTROL_PROMPT_HASH,
        "input_representation": "DETERMINISTIC_ROLE_LABELED_REVIEW_CASE",
    },
}

SOURCE_LOCATOR_ROLE = "SOURCE_LOCATOR"
IDENTITY_SCOPE_ROLE = "USER_PROVIDED_IDENTITY_OR_BUSINESS_SCOPE"
CONTEXT_ROLE = "USER_PROVIDED_CONTEXT"
LOCATOR_BOUNDARY = "URL_OR_DOMAIN_PATH_IS_NOT_ASSERTED_PRODUCT_OR_BRAND_IDENTITY"

_WHITESPACE = re.compile(r"\s")


def _trim_optional(value: Any) -> str | None:
    if value is None:
        return None
    trimmed = str(value).strip()
    return trimmed or None


def _source_locator_host(value: str) -> str | None:
    """Return a host only for an explicitly observable URL/domain shape."""

    if _WHITESPACE.search(value):
        return None
    candidate = value if "://" in value else f"https://{value}"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    if parsed.scheme.casefold() not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = parsed.hostname
    if host is None or "." not in host:
        return None
    return host.casefold().rstrip(".")


def _role_labeled_value(*, role: str, value: str, host: str | None = None) -> str:
    lines = [f"[ROLE: {role}]"]
    if host is not None:
        lines.extend((f"[HOST: {host}]", f"[BOUNDARY: {LOCATOR_BOUNDARY}]"))
    lines.extend(("[VALUE]", value))
    return "\n".join(lines)


def build_input_views(review_case: Mapping[str, Any]) -> dict[str, Any]:
    """Build raw and role-labeled views without semantic rewrite or inference."""

    if set(review_case) != gate_v3.RUNTIME_REVIEW_CASE_FIELDS:
        raise RuntimeError("INPUT_SEMANTICS_DIAGNOSTIC_BLOCKED: review-case contract drift")
    gate_v3.assert_runtime_payload_is_gt_blind(review_case)

    raw_gate_input = dict(review_case)
    brand_or_domain = _trim_optional(review_case.get("brand_or_domain"))
    context_notes = _trim_optional(review_case.get("context_notes"))
    host = _source_locator_host(brand_or_domain) if brand_or_domain else None

    role_labeled_gate_input = dict(review_case)
    if brand_or_domain is None:
        role_labeled_gate_input["brand_or_domain"] = None
        brand_audit = {"role": None, "value": None, "host": None}
    elif host is not None:
        role_labeled_gate_input["brand_or_domain"] = _role_labeled_value(
            role=SOURCE_LOCATOR_ROLE,
            value=brand_or_domain,
            host=host,
        )
        brand_audit = {
            "role": SOURCE_LOCATOR_ROLE,
            "value": brand_or_domain,
            "host": host,
            "boundary": LOCATOR_BOUNDARY,
        }
    else:
        role_labeled_gate_input["brand_or_domain"] = _role_labeled_value(
            role=IDENTITY_SCOPE_ROLE,
            value=brand_or_domain,
        )
        brand_audit = {
            "role": IDENTITY_SCOPE_ROLE,
            "value": brand_or_domain,
            "host": None,
        }

    if context_notes is None:
        role_labeled_gate_input["context_notes"] = None
        context_audit = {"role": None, "value": None}
    else:
        role_labeled_gate_input["context_notes"] = _role_labeled_value(
            role=CONTEXT_ROLE,
            value=context_notes,
        )
        context_audit = {"role": CONTEXT_ROLE, "value": context_notes}

    gate_v3.assert_runtime_payload_is_gt_blind(role_labeled_gate_input)
    return {
        "raw_gate_input": raw_gate_input,
        "role_labeled_gate_input": role_labeled_gate_input,
        "normalization_audit": {
            "adapter_version": "input_semantics_role_label_v1",
            "brand_or_domain": brand_audit,
            "context_notes": context_audit,
            "operations": [
                "trim_optional_fields",
                "empty_string_to_null",
                "classify_locator_from_string_shape_only",
                "extract_locator_host_when_observable",
                "add_internal_role_labels",
            ],
            "prohibited_operations_not_performed": [
                "url_slug_to_entity",
                "source_or_candidate_case_to_entity",
                "candidate_translation_to_correct_translation",
                "natural_language_rewrite_translation_or_summary",
                "external_retrieval",
                "human_gt_or_evidence_verdict_access",
            ],
        },
    }


def prepare_specs() -> list[dict[str, Any]]:
    specs = gate_v3.load_development_inputs()
    prepared = []
    for spec in specs:
        views = build_input_views(spec["review_case"])
        prepared.append({**spec, "input_views": views})
    return prepared


def expected_request_count(specs: list[dict[str, Any]], repeat_count: int) -> int:
    scorable = sum(spec["pre_gate_failure"] is None for spec in specs)
    return scorable * len(VARIANTS) * repeat_count


def _prediction_base(
    spec: Mapping[str, Any], *, variant: str, repeat_index: int, call_order: int
) -> dict[str, Any]:
    return {
        "case_id": spec["corpus_id"],
        "cohort": spec["cohort"],
        "variant": variant,
        "repeat_index": repeat_index,
        "call_order": call_order,
        "frozen_baseline_source": spec["frozen_baseline_source"],
    }


def _run_one_prediction(
    client: Any,
    *,
    spec: Mapping[str, Any],
    variant: str,
    repeat_index: int,
    call_order: int,
    loader: PostEvalControlPromptLoader,
) -> dict[str, Any]:
    base = _prediction_base(
        spec,
        variant=variant,
        repeat_index=repeat_index,
        call_order=call_order,
    )
    if spec["pre_gate_failure"] is not None:
        return {
            **base,
            "prediction": None,
            "terminology": None,
            "processing_failure": spec["pre_gate_failure"],
        }

    input_key = (
        "raw_gate_input"
        if variant == "C1_RAW_V3"
        else "role_labeled_gate_input"
    )
    gate_input = spec["input_views"][input_key]
    gate_v3.assert_runtime_payload_is_gt_blind(gate_input)
    try:
        decision, _ = invoke_post_eval_control_classifier(
            client,
            case_id=(
                f"input-semantics-{variant}-r{repeat_index}-{spec['corpus_id']}"
            ),
            review_case_fields=gate_input,
            evaluations=spec["evaluations"],
            prompt_version=POST_EVAL_CONTROL_PROMPT_VERSION,
            prompt_loader=loader,
        )
    except Exception as error:
        return {
            **base,
            "prediction": None,
            "terminology": None,
            "processing_failure": {
                "stage": "POST_EVAL_CONTROL_GATE",
                "error_code": getattr(error, "error_code", type(error).__name__),
                "message": str(error),
            },
        }
    terminology = decision.terminology.model_dump(mode="json")
    return {
        **base,
        "prediction": terminology["requires_external_evidence"],
        "terminology": terminology,
        "processing_failure": None,
    }


def run_all_gate_predictions(
    client: Any,
    *,
    specs: list[dict[str, Any]],
    repeat_count: int,
) -> dict[str, list[dict[str, Any]]]:
    """Run paired Gate calls only; this function cannot load Human GT."""

    loader = PostEvalControlPromptLoader(
        prompt_version=POST_EVAL_CONTROL_PROMPT_VERSION
    )
    predictions = {variant: [] for variant in VARIANTS}
    call_order = 0
    variant_names = list(VARIANTS)
    for repeat_index in range(1, repeat_count + 1):
        # Reverse every second repeat to reduce systematic C1-first ordering bias.
        repeat_order = (
            variant_names if repeat_index % 2 else list(reversed(variant_names))
        )
        for spec in specs:
            for variant in repeat_order:
                call_order += 1
                predictions[variant].append(
                    _run_one_prediction(
                        client,
                        spec=spec,
                        variant=variant,
                        repeat_index=repeat_index,
                        call_order=call_order,
                        loader=loader,
                    )
                )
    return predictions


def _aggregate_runs(rows: list[dict[str, Any]], repeat_count: int) -> dict[str, Any]:
    valid = [row for row in rows if row["prediction"] is not None]
    values = [bool(row["prediction"]) for row in valid]
    counts = Counter(values)
    aggregate_prediction = None
    if len(valid) == repeat_count:
        aggregate_prediction = counts[True] > counts[False]
    terms = [
        row["terminology"]["term_candidate"]
        for row in valid
        if row["terminology"] is not None
    ]
    reasons = [
        row["terminology"]["reason"]
        for row in valid
        if row["terminology"] is not None
    ]
    return {
        "aggregate_prediction": aggregate_prediction,
        "aggregation_rule": "strict_three_valid_then_majority",
        "valid_repeat_count": len(valid),
        "failed_repeat_count": repeat_count - len(valid),
        "positive_repeat_count": counts[True],
        "negative_repeat_count": counts[False],
        "prediction_unanimous": len(valid) == repeat_count and len(counts) == 1,
        "prediction_flip_observed": len(counts) > 1,
        "term_candidate_values": terms,
        "term_candidate_unanimous": len(set(terms)) <= 1,
        "unique_reason_count": len(set(reasons)),
    }


def _classification(prediction: bool | None, expected: bool) -> str | None:
    if prediction is None:
        return None
    if prediction and expected:
        return "TP"
    if prediction and not expected:
        return "FP"
    if not prediction and not expected:
        return "TN"
    return "FN"


def _normalize_term(value: str | None) -> str | None:
    if value is None:
        return None
    return " ".join(value.casefold().split())


def compare_candidate_breadth(
    c1_term: str | None, c2_term: str | None
) -> str:
    """Return a conservative lexical breadth signal, not a semantic judgment."""

    c1 = _normalize_term(c1_term)
    c2 = _normalize_term(c2_term)
    if c1 is None or c2 is None:
        return "NOT_COMPARABLE"
    if c1 == c2:
        return "EQUAL"
    if c1 in c2:
        return "C2_CLEARLY_BROADER"
    if c2 in c1:
        return "C2_CLEARLY_NARROWER"
    return "MANUAL_REVIEW_INCOMPARABLE"


def _case_rows(
    predictions: list[dict[str, Any]], case_id: str
) -> list[dict[str, Any]]:
    return sorted(
        (row for row in predictions if row["case_id"] == case_id),
        key=lambda row: row["repeat_index"],
    )


def _metric_rows(
    predictions: list[dict[str, Any]],
    labels: Mapping[str, bool],
    repeat_count: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    case_ids = sorted({row["case_id"] for row in predictions})
    aggregate_rows = []
    for case_id in case_ids:
        rows = _case_rows(predictions, case_id)
        stability = _aggregate_runs(rows, repeat_count)
        representative = next(
            (row["terminology"] for row in rows if row["terminology"] is not None),
            None,
        )
        aggregate_rows.append(
            {
                "case_id": case_id,
                "prediction": stability["aggregate_prediction"],
                "terminology": representative,
                "processing_failure": (
                    None
                    if stability["aggregate_prediction"] is not None
                    else {"error_code": "INCOMPLETE_REPEATS"}
                ),
            }
        )
    by_repeat = {
        str(repeat_index): gate_v3.compute_confusion(
            [
                row
                for row in predictions
                if row["repeat_index"] == repeat_index
            ],
            labels,
        )
        for repeat_index in range(1, repeat_count + 1)
    }
    return aggregate_rows, {
        "aggregate_majority": gate_v3.compute_confusion(aggregate_rows, labels),
        "by_repeat": by_repeat,
    }


def build_artifact(
    *,
    specs: list[dict[str, Any]],
    predictions_by_variant: Mapping[str, list[dict[str, Any]]],
    labels: Mapping[str, bool],
    frozen_input_hashes: Mapping[str, str],
    provider_metadata: Mapping[str, Any],
    started_at: str,
    repeat_count: int,
) -> dict[str, Any]:
    """Join GT after prediction and build a complete paired audit artifact."""

    aggregate_by_variant: dict[str, list[dict[str, Any]]] = {}
    metrics: dict[str, Any] = {}
    for variant, predictions in predictions_by_variant.items():
        aggregate_rows, variant_metrics = _metric_rows(
            predictions, labels, repeat_count
        )
        aggregate_by_variant[variant] = aggregate_rows
        metrics[variant] = variant_metrics

    cases = []
    breadth_audit = []
    for spec in specs:
        case_id = spec["corpus_id"]
        expected = labels[case_id]
        c1_rows = [
            {
                **row,
                "classification": _classification(row["prediction"], expected),
            }
            for row in _case_rows(predictions_by_variant["C1_RAW_V3"], case_id)
        ]
        c2_rows = [
            {
                **row,
                "classification": _classification(row["prediction"], expected),
            }
            for row in _case_rows(
                predictions_by_variant["C2_ROLE_LABELED_V3"], case_id
            )
        ]
        c1_stability = _aggregate_runs(c1_rows, repeat_count)
        c2_stability = _aggregate_runs(c2_rows, repeat_count)
        paired_breadth = []
        for c1, c2 in zip(c1_rows, c2_rows, strict=True):
            c1_term = (
                c1["terminology"]["term_candidate"] if c1["terminology"] else None
            )
            c2_term = (
                c2["terminology"]["term_candidate"] if c2["terminology"] else None
            )
            comparison = compare_candidate_breadth(c1_term, c2_term)
            item = {
                "case_id": case_id,
                "repeat_index": c1["repeat_index"],
                "c1_term_candidate": c1_term,
                "c2_term_candidate": c2_term,
                "comparison": comparison,
            }
            paired_breadth.append(item)
            breadth_audit.append(item)

        cases.append(
            {
                "case_id": case_id,
                "cohort": spec["cohort"],
                "raw_gate_input": spec["input_views"]["raw_gate_input"],
                "role_labeled_gate_input": spec["input_views"][
                    "role_labeled_gate_input"
                ],
                "normalization_audit": spec["input_views"]["normalization_audit"],
                "human_gt_joined_post_prediction": expected,
                "C1_RAW_V3": {
                    "runs": c1_rows,
                    "stability": c1_stability,
                    "classification": _classification(
                        c1_stability["aggregate_prediction"], expected
                    ),
                },
                "C2_ROLE_LABELED_V3": {
                    "runs": c2_rows,
                    "stability": c2_stability,
                    "classification": _classification(
                        c2_stability["aggregate_prediction"], expected
                    ),
                },
                "paired_term_candidate_breadth": paired_breadth,
            }
        )

    c1_aggregate = metrics["C1_RAW_V3"]["aggregate_majority"]
    c2_aggregate = metrics["C2_ROLE_LABELED_V3"]["aggregate_majority"]
    mkt_007 = next(case for case in cases if case["case_id"] == "MKT-007")
    clearly_broader = [
        row for row in breadth_audit if row["comparison"] == "C2_CLEARLY_BROADER"
    ]
    incomparable = [
        row
        for row in breadth_audit
        if row["comparison"] == "MANUAL_REVIEW_INCOMPARABLE"
    ]
    hard_acceptance = {
        "fn_zero_in_every_c2_repeat": all(
            metric["counts"]["FN"] == 0
            for metric in metrics["C2_ROLE_LABELED_V3"]["by_repeat"].values()
        ),
        "aggregate_fn_zero": c2_aggregate["counts"]["FN"] == 0,
        "mkt_007_tp_in_every_c2_repeat": all(
            row["prediction"] is True
            for row in mkt_007["C2_ROLE_LABELED_V3"]["runs"]
        ),
        "aggregate_fp_reduction": (
            c1_aggregate["counts"]["FP"] - c2_aggregate["counts"]["FP"]
        ),
        "fp_reduced_by_at_least_one": (
            c2_aggregate["counts"]["FP"] <= c1_aggregate["counts"]["FP"] - 1
        ),
        "gt_leakage_guard_passed": True,
        "no_c2_clearly_broader_term_candidate": not clearly_broader,
        "term_candidate_manual_review_required": bool(incomparable),
        "reason_locator_vs_identity_manual_review_required": True,
        "option_b_automatic_status": "NO_GO"
        if (
            c2_aggregate["counts"]["FN"] != 0
            or not all(
                row["prediction"] is True
                for row in mkt_007["C2_ROLE_LABELED_V3"]["runs"]
            )
        )
        else "PENDING_MANUAL_ACCEPTANCE_REVIEW",
    }

    return {
        "artifact_id": "development_input_semantics_gate_v3_diagnostic_v1",
        "status": "COMPLETED",
        "scope": "DEVELOPMENT_GATE_ONLY",
        "started_at": started_at,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "repeat_count_per_variant": repeat_count,
        "case_count": len(specs),
        "scorable_case_count": sum(
            spec["pre_gate_failure"] is None for spec in specs
        ),
        "logical_gate_request_count": expected_request_count(specs, repeat_count),
        "claim_boundaries": {
            "not_holdout": True,
            "not_runtime_integration": True,
            "human_gt_joined_only_after_all_predictions": True,
            "gate_only_no_node03_retrieval_assessor_node04_node05": True,
            "single_case_differences_may_include_model_variance": True,
        },
        "model_variance_design": {
            "temperature": "OMITTED_BY_PROVIDER",
            "top_p": "OMITTED_BY_PROVIDER",
            "seed": "NOT_SUPPORTED_BY_CURRENT_PROVIDER_OR_DOCUMENTED_CHAT_API",
            "repeat_strategy": "C1_AND_C2_EACH_THREE_TIMES_PAIRED_BY_CASE",
            "variant_order": "C1_FIRST_ODD_REPEATS_C2_FIRST_EVEN_REPEATS",
        },
        "comparison_control": {
            "same_cases": True,
            "same_frozen_node02_outputs": True,
            "same_prompt_v3": True,
            "same_provider_model_settings": True,
            "only_input_representation_differs": True,
        },
        "variants": VARIANTS,
        "provider_public_metadata": dict(provider_metadata),
        "frozen_input_hashes": dict(frozen_input_hashes),
        "metrics": metrics,
        "hard_acceptance": hard_acceptance,
        "term_candidate_breadth_audit": breadth_audit,
        "cases": cases,
    }


def write_new_artifact(value: Mapping[str, Any]) -> None:
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")


def build_dry_run_report(
    specs: list[dict[str, Any]], repeat_count: int
) -> dict[str, Any]:
    logical_requests = expected_request_count(specs, repeat_count)
    return {
        "status": "DRY_RUN_READY_NO_API_CALLED",
        "repeat_count_per_variant": repeat_count,
        "case_count": len(specs),
        "scorable_case_count": sum(
            spec["pre_gate_failure"] is None for spec in specs
        ),
        "variant_count": len(VARIANTS),
        "logical_gate_request_count": logical_requests,
        "maximum_physical_http_attempts_with_retries": logical_requests * 3,
        "output_artifact": str(OUTPUT.relative_to(ROOT)),
        "prompt_version": POST_EVAL_CONTROL_PROMPT_VERSION,
        "prompt_hash": POST_EVAL_CONTROL_PROMPT_HASH,
        "model_requests_enabled": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually invoke DeepSeek and write the new diagnostic artifact.",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        choices=(1, 3),
        default=DEFAULT_REPEAT_COUNT,
    )
    arguments = parser.parse_args(argv)

    frozen_input_hashes = gate_v3.verify_frozen_inputs()
    specs = prepare_specs()
    dry_run = build_dry_run_report(specs, arguments.repeats)
    if not arguments.execute:
        print(json.dumps(dry_run, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if OUTPUT.exists():
        raise RuntimeError(
            f"INPUT_SEMANTICS_DIAGNOSTIC_BLOCKED: output already exists: {OUTPUT}"
        )
    started_at = datetime.now(timezone.utc).isoformat()
    provider = create_comparative_deepseek_provider()
    try:
        predictions = run_all_gate_predictions(
            provider,
            specs=specs,
            repeat_count=arguments.repeats,
        )
        provider_metadata = provider.public_metadata
    finally:
        provider.close()

    # Safety boundary: no Human GT is loaded until every C1/C2 call has ended.
    human_gt = gate_v3.load_human_gt_after_predictions()
    artifact = build_artifact(
        specs=specs,
        predictions_by_variant=predictions,
        labels=human_gt,
        frozen_input_hashes=frozen_input_hashes,
        provider_metadata=provider_metadata,
        started_at=started_at,
        repeat_count=arguments.repeats,
    )
    write_new_artifact(artifact)
    print(
        json.dumps(
            {
                "status": "COMPLETED",
                "output": str(OUTPUT.relative_to(ROOT)),
                "hard_acceptance": artifact["hard_acceptance"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
