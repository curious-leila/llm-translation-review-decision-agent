"""Development-only C0(v2) vs C1(v3) Evidence Need Gate diagnostic.

This runner invokes only the NODE-02 Post-Eval Control classifier.  It never
enters NODE03, NODE04, or NODE05.  Human GT is loaded only after every Gate
prediction has completed.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import openpyxl

from review_triage.day2_baselines import create_comparative_deepseek_provider
from review_triage.llm import invoke_post_eval_control_classifier
from review_triage.prompts import (
    POST_EVAL_CONTROL_V3_PROMPT_HASH as POST_EVAL_CONTROL_PROMPT_HASH,
    POST_EVAL_CONTROL_V3_PROMPT_VERSION as POST_EVAL_CONTROL_PROMPT_VERSION,
    POST_EVAL_CONTROL_V2_PROMPT_HASH,
    POST_EVAL_CONTROL_V2_PROMPT_VERSION,
    PostEvalControlPromptLoader,
)
from review_triage.schemas import (
    AccuracyDetails,
    AudienceDetails,
    BaselineDimensionEvaluation,
    BaselineTerminologyDetails,
    Dimension,
    LocaleDetails,
)


ROOT = Path(__file__).resolve().parents[1]
SPLIT = ROOT / "artifacts/day2_gate_a/day2_source_cluster_split_proposal_v2.json"
CANDIDATES = ROOT / "artifacts/day2_gate_a/dev_candidate_translations_v2.json"
SOURCE_METADATA = (
    ROOT / "artifacts/day2_gate_a/development_candidate_cluster_manifest_v1.json"
)
FROZEN_NODE02_RESULTS = (
    ROOT / "artifacts/day2_formal_v1/formal_development_abc_results_v1.json"
)
HUMAN_GT_XLSX = ROOT / "artifacts/day2_gate_a/dev_human_ground_truth_blind_v2.xlsx"
OUTPUT = (
    ROOT
    / "artifacts/evidence_need_gate_v3"
    / "development_gate_diagnostic_v1.json"
)

FROZEN_INPUT_HASHES = {
    SPLIT: "c8182882fd95345141170e8c51d2cde9696a04581b559e83fdee78cce3292e9a",
    CANDIDATES: "b839f0e4e1214df5cea951a603bacfacf69587fd55219bca3060099f0678536f",
    SOURCE_METADATA: "1593b22d0d7e6cd8c517f57ba2d39b4707048bc4f8d00378a3d7469da31565b5",
    FROZEN_NODE02_RESULTS: "2b7018609c13fad31a00771a4257f2311da71bf5f907b10f29d409b06c2a1df1",
    HUMAN_GT_XLSX: "4070e6b43caa5fc97a408e347e0f04ac48bbce6bf60437b5431aff5538ce20ef",
}

VARIANTS = {
    "C0_V2": {
        "prompt_version": POST_EVAL_CONTROL_V2_PROMPT_VERSION,
        "prompt_hash": POST_EVAL_CONTROL_V2_PROMPT_HASH,
    },
    "C1_V3": {
        "prompt_version": POST_EVAL_CONTROL_PROMPT_VERSION,
        "prompt_hash": POST_EVAL_CONTROL_PROMPT_HASH,
    },
}

ACCEPTANCE_EXPECTATIONS = {
    "MKT-007": True,
    "UI-006": True,
    "CS-010": True,
    "MKT-020": True,
    "UI-003": False,
}

RUNTIME_REVIEW_CASE_FIELDS = {
    "source_text",
    "translation_text",
    "content_type",
    "brand_or_domain",
    "context_notes",
    "source_language",
    "target_locale",
}

FORBIDDEN_RUNTIME_KEY_FRAGMENTS = (
    "human_gt",
    "human_notes",
    "human_severity",
    "human_corrected",
    "corrected_translation",
    "evidence_verdict",
    "human_final_disposition",
)


def sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_frozen_inputs() -> dict[str, str]:
    observed: dict[str, str] = {}
    for path, expected in FROZEN_INPUT_HASHES.items():
        actual = sha256_bytes(path)
        if actual != expected:
            raise RuntimeError(
                f"GATE_DIAGNOSTIC_BLOCKED: {path} expected {expected}, observed {actual}"
            )
        observed[str(path.relative_to(ROOT))] = actual
    return observed


def assert_runtime_payload_is_gt_blind(value: Any, *, path: str = "runtime") -> None:
    """Reject human-label fields before any model invocation."""

    if isinstance(value, Mapping):
        for key, nested in value.items():
            normalized_key = str(key).casefold()
            if any(fragment in normalized_key for fragment in FORBIDDEN_RUNTIME_KEY_FRAGMENTS):
                raise RuntimeError(
                    f"GATE_DIAGNOSTIC_BLOCKED: forbidden GT field at {path}.{key}"
                )
            assert_runtime_payload_is_gt_blind(nested, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            assert_runtime_payload_is_gt_blind(nested, path=f"{path}[{index}]")


def _baseline_details(row: Mapping[str, Any]) -> Any:
    dimension = Dimension(row["dimension"])
    details = row["dimension_specific"]
    if dimension == Dimension.TERMINOLOGY:
        return BaselineTerminologyDetails(term_type=details.get("term_type"))
    if dimension == Dimension.ACCURACY:
        return AccuracyDetails(
            adjacent_correction=details.get("adjacent_correction"),
            boundary_risk=details.get("boundary_risk"),
        )
    if dimension == Dimension.LOCALE:
        return LocaleDetails(
            locale_element=details.get("locale_element"),
            boundary_risk=details.get("boundary_risk"),
        )
    return AudienceDetails(audience_element=details.get("audience_element"))


def _parse_frozen_evaluations(
    rows: list[Mapping[str, Any]],
) -> list[BaselineDimensionEvaluation]:
    evaluations = [
        BaselineDimensionEvaluation(
            case_id=str(row["case_id"]),
            dimension=Dimension(row["dimension"]),
            severity=row["severity"],
            q1=str(row["q1"]),
            q2=str(row["q2"]),
            notes=str(row["notes"]),
            model_reported_sources=list(row.get("model_reported_sources") or []),
            dimension_specific=_baseline_details(row),
            model_version=str(row["model_version"]),
            prompt_version=str(row["prompt_version"]),
            prompt_path=str(row["prompt_path"]),
            prompt_hash=str(row["prompt_hash"]),
            llm_run_id=str(row["llm_run_id"]),
            created_at=row["created_at"],
        )
        for row in rows
    ]
    if len(evaluations) != len(Dimension) or {
        item.dimension for item in evaluations
    } != set(Dimension):
        raise ValueError("frozen NODE02 output does not contain exactly four dimensions")
    return evaluations


def load_development_inputs() -> list[dict[str, Any]]:
    """Load GT-blind case inputs plus one frozen NODE02 baseline per Case."""

    split = json.loads(SPLIT.read_text(encoding="utf-8"))
    candidates = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    metadata = json.loads(SOURCE_METADATA.read_text(encoding="utf-8"))
    if FROZEN_NODE02_RESULTS.exists():
        formal = json.loads(FROZEN_NODE02_RESULTS.read_text(encoding="utf-8"))
    else:
        # The frozen day2 formal baseline is a local-only engineering artifact
        # and is intentionally not versioned. Fall back to the already-defined
        # FROZEN_BASELINE_UNAVAILABLE path so the GT-blind input contract can
        # still be validated from a clean checkout.
        formal = {"results": []}

    by_candidate = {item["case_id"]: item for item in candidates["candidates"]}
    by_metadata = {item["corpus_id"]: item for item in metadata["cases"]}
    partitions = split["partitions"]
    cohort_by_id = {
        **{
            case_id: "NATURALISTIC"
            for case_id in partitions["DEVELOPMENT_NATURALISTIC"]["case_ids"]
        },
        **{
            case_id: "CHALLENGE"
            for case_id in partitions["DEVELOPMENT_AGENT_CHALLENGE"]["case_ids"]
        },
    }
    if len(cohort_by_id) != 24 or set(cohort_by_id) != set(by_candidate):
        raise RuntimeError(
            "GATE_DIAGNOSTIC_BLOCKED: inputs do not form the exact 24-case Development set"
        )

    rows_by_case: dict[str, list[dict[str, Any]]] = {}
    for row in formal["results"]:
        rows_by_case.setdefault(row["corpus_id"], []).append(row)

    priority = {"C_AGENT": 0, "B_FIXED": 1, "A_LLM_ONLY": 2}
    specs: list[dict[str, Any]] = []
    for corpus_id in sorted(cohort_by_id):
        candidate = by_candidate[corpus_id]
        source = by_metadata[corpus_id]
        review_case = {
            "source_text": candidate["source_text"],
            "translation_text": candidate["candidate_translation"],
            "content_type": source["content_type"],
            "brand_or_domain": source["brand_or_domain"],
            "context_notes": None,
            "source_language": "en",
            "target_locale": "zh-CN",
        }
        if set(review_case) != RUNTIME_REVIEW_CASE_FIELDS:
            raise RuntimeError("GATE_DIAGNOSTIC_BLOCKED: runtime input contract drift")
        assert_runtime_payload_is_gt_blind(review_case)

        candidates_with_four = [
            row
            for row in rows_by_case.get(corpus_id, [])
            if len(row.get("dimension_outputs") or []) == len(Dimension)
        ]
        candidates_with_four.sort(
            key=lambda row: priority.get(row["system_variant"], 99)
        )
        selected = candidates_with_four[0] if candidates_with_four else None
        baseline_error = None
        evaluations: list[BaselineDimensionEvaluation] | None = None
        if selected is None:
            baseline_error = {
                "stage": "FROZEN_NODE02_BASELINE",
                "error_code": "FROZEN_BASELINE_UNAVAILABLE",
                "message": "No existing formal result contains all four frozen NODE02 outputs.",
            }
        else:
            try:
                evaluations = _parse_frozen_evaluations(selected["dimension_outputs"])
            except Exception as error:
                baseline_error = {
                    "stage": "FROZEN_NODE02_BASELINE",
                    "error_code": "FROZEN_BASELINE_SCHEMA_MISMATCH",
                    "message": f"{type(error).__name__}: {error}",
                }

        specs.append(
            {
                "corpus_id": corpus_id,
                "cohort": cohort_by_id[corpus_id],
                "review_case": review_case,
                "raw_input_audit": {
                    "source_ref": source["source_ref"],
                    "source_text_fingerprint_sha256": source[
                        "source_text_fingerprint_sha256"
                    ],
                    "identity_normalization": "NONE_RAW_FROZEN_BRAND_OR_DOMAIN_PRESERVED",
                },
                "frozen_baseline_source": (
                    {
                        "artifact": str(FROZEN_NODE02_RESULTS.relative_to(ROOT)),
                        "system_variant": selected["system_variant"],
                        "run_id": selected["run_id"],
                    }
                    if selected is not None
                    else None
                ),
                "evaluations": evaluations,
                "pre_gate_failure": baseline_error,
            }
        )
    return specs


def run_variant_predictions(
    client: Any,
    *,
    specs: list[dict[str, Any]],
    variant: str,
    prompt_version: str,
) -> list[dict[str, Any]]:
    """Run one Gate variant without accepting or loading Human GT."""

    loader = PostEvalControlPromptLoader(prompt_version=prompt_version)
    predictions: list[dict[str, Any]] = []
    for spec in specs:
        base = {
            "case_id": spec["corpus_id"],
            "cohort": spec["cohort"],
            "variant": variant,
            "frozen_baseline_source": spec["frozen_baseline_source"],
        }
        if spec["pre_gate_failure"] is not None:
            predictions.append(
                {
                    **base,
                    "prediction": None,
                    "terminology": None,
                    "processing_failure": spec["pre_gate_failure"],
                }
            )
            continue
        assert_runtime_payload_is_gt_blind(spec["review_case"])
        try:
            decision, _ = invoke_post_eval_control_classifier(
                client,
                case_id=f"gate-diagnostic-{spec['corpus_id']}",
                review_case_fields=spec["review_case"],
                evaluations=spec["evaluations"],
                prompt_version=prompt_version,
                prompt_loader=loader,
            )
        except Exception as error:
            predictions.append(
                {
                    **base,
                    "prediction": None,
                    "terminology": None,
                    "processing_failure": {
                        "stage": "POST_EVAL_CONTROL_GATE",
                        "error_code": getattr(error, "error_code", type(error).__name__),
                        "message": str(error),
                    },
                }
            )
            continue
        terminology = decision.terminology.model_dump(mode="json")
        predictions.append(
            {
                **base,
                "prediction": terminology["requires_external_evidence"],
                "terminology": terminology,
                "processing_failure": None,
            }
        )
    return predictions


def load_human_gt_after_predictions() -> dict[str, bool]:
    """Load only the Gate label, after C0 and C1 predictions are complete."""

    workbook = openpyxl.load_workbook(HUMAN_GT_XLSX, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        headers = [str(value).strip() if value is not None else "" for value in next(rows)]
        required = {"case_id", "external_support_required_terminology"}
        if not required.issubset(headers):
            raise RuntimeError(
                "GATE_DIAGNOSTIC_BLOCKED: Human GT lacks Gate label columns"
            )
        case_index = headers.index("case_id")
        label_index = headers.index("external_support_required_terminology")
        labels: dict[str, bool] = {}
        for row in rows:
            case_id = row[case_index]
            if not case_id:
                continue
            raw_label = row[label_index]
            if isinstance(raw_label, bool):
                label = raw_label
            elif str(raw_label).strip().casefold() in {"true", "1", "yes"}:
                label = True
            elif str(raw_label).strip().casefold() in {"false", "0", "no"}:
                label = False
            else:
                raise RuntimeError(
                    f"GATE_DIAGNOSTIC_BLOCKED: invalid terminology label for {case_id}"
                )
            labels[str(case_id)] = label
    finally:
        workbook.close()
    if len(labels) != 24:
        raise RuntimeError(
            f"GATE_DIAGNOSTIC_BLOCKED: expected 24 Human GT labels, observed {len(labels)}"
        )
    return labels


def compute_confusion(
    predictions: list[dict[str, Any]], labels: Mapping[str, bool]
) -> dict[str, Any]:
    buckets = {key: [] for key in ("TP", "FP", "TN", "FN")}
    failures = []
    positive_audit = []
    for row in predictions:
        prediction = row["prediction"]
        if prediction is None:
            failures.append(
                {
                    "case_id": row["case_id"],
                    "failure": row["processing_failure"],
                }
            )
            continue
        expected = labels[row["case_id"]]
        bucket = (
            "TP"
            if prediction and expected
            else "FP"
            if prediction and not expected
            else "TN"
            if not prediction and not expected
            else "FN"
        )
        buckets[bucket].append(row["case_id"])
        if prediction:
            positive_audit.append(
                {
                    "case_id": row["case_id"],
                    "term_candidate": row["terminology"]["term_candidate"],
                    "evidence_need": row["terminology"]["evidence_need"],
                    "reason": row["terminology"]["reason"],
                }
            )

    for values in buckets.values():
        values.sort()
    tp, fp, tn, fn = (len(buckets[key]) for key in ("TP", "FP", "TN", "FN"))
    return {
        "confusion": buckets,
        "counts": {"TP": tp, "FP": fp, "TN": tn, "FN": fn},
        "evidence_need_recall": {
            "numerator": tp,
            "denominator": tp + fn,
            "value": tp / (tp + fn) if tp + fn else None,
        },
        "false_trigger_rate": {
            "definition": "FP / (FP + TN) among successfully scored Development cases",
            "numerator": fp,
            "denominator": fp + tn,
            "value": fp / (fp + tn) if fp + tn else None,
        },
        "processing_failure_count": len(failures),
        "processing_failures": failures,
        "predicted_positive_audit": positive_audit,
    }


def build_artifact(
    *,
    predictions_by_variant: Mapping[str, list[dict[str, Any]]],
    labels: Mapping[str, bool],
    frozen_input_hashes: Mapping[str, str],
    provider_metadata: Mapping[str, Any],
    started_at: str,
) -> dict[str, Any]:
    metrics = {
        variant: compute_confusion(predictions, labels)
        for variant, predictions in predictions_by_variant.items()
    }
    acceptance = {
        case_id: {
            "expected": expected,
            **{
                variant: next(
                    row["prediction"]
                    for row in predictions
                    if row["case_id"] == case_id
                )
                for variant, predictions in predictions_by_variant.items()
            },
        }
        for case_id, expected in ACCEPTANCE_EXPECTATIONS.items()
    }
    return {
        "artifact_id": "development_evidence_need_gate_v3_diagnostic_v1",
        "status": "COMPLETED",
        "scope": "DEVELOPMENT_ONLY",
        "started_at": started_at,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "claim_boundaries": {
            "not_holdout": True,
            "not_node03_effectiveness": True,
            "not_production_reliability": True,
            "human_gt_joined_only_after_all_predictions": True,
            "gate_only_no_node03_node04_node05": True,
        },
        "case_count": 24,
        "scoring_label": "external_support_required_terminology",
        "false_trigger_rate_definition": "FP / (FP + TN)",
        "input_semantics": {
            "external_schema_shape_changed": False,
            "brand_or_domain": "Neutral product/brand/business-domain/source-locator identity scope.",
            "context_notes": "Neutral source scenario/content purpose/product-page identity.",
            "normalization": "No value normalization; frozen GT-blind brand_or_domain and null context_notes preserved.",
            "gt_fields_in_runtime_input": False,
        },
        "comparison_control": {
            "same_cases": True,
            "same_frozen_node02_outputs": True,
            "same_provider_model_settings": True,
            "only_prompt_version_differs_at_runtime": True,
            "frozen_baseline_selection_priority": [
                "C_AGENT",
                "B_FIXED",
                "A_LLM_ONLY",
            ],
        },
        "prompt_variants": VARIANTS,
        "provider_public_metadata": dict(provider_metadata),
        "frozen_input_hashes": dict(frozen_input_hashes),
        "acceptance_sanity_check": acceptance,
        "metrics": metrics,
        "predictions": dict(predictions_by_variant),
    }


def write_new_artifact(value: Mapping[str, Any]) -> None:
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")


def main() -> int:
    if OUTPUT.exists():
        raise RuntimeError(f"GATE_DIAGNOSTIC_BLOCKED: output already exists: {OUTPUT}")
    started_at = datetime.now(timezone.utc).isoformat()
    frozen_input_hashes = verify_frozen_inputs()
    specs = load_development_inputs()
    provider = create_comparative_deepseek_provider()
    try:
        predictions_by_variant = {
            variant: run_variant_predictions(
                provider,
                specs=specs,
                variant=variant,
                prompt_version=config["prompt_version"],
            )
            for variant, config in VARIANTS.items()
        }
        provider_metadata = provider.public_metadata
    finally:
        provider.close()

    # Deliberately after every C0/C1 prediction; labels cannot enter runtime.
    human_gt = load_human_gt_after_predictions()
    artifact = build_artifact(
        predictions_by_variant=predictions_by_variant,
        labels=human_gt,
        frozen_input_hashes=frozen_input_hashes,
        provider_metadata=provider_metadata,
        started_at=started_at,
    )
    write_new_artifact(artifact)
    compact = {
        variant: artifact["metrics"][variant]["counts"] for variant in VARIANTS
    }
    print(json.dumps({"status": "COMPLETED", "metrics": compact}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
