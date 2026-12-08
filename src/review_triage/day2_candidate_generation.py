"""Generate one frozen Day 2 candidate translation per frozen Development source.

This module deliberately does not construct or run the review workflow.  It only
uses the existing DeepSeek adapter's environment-based configuration, structured
retry behavior, and sanitized errors.
"""

from __future__ import annotations

import csv
import hashlib
import json
from argparse import ArgumentParser
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from review_triage.prompts import RenderedStructuredPrompt
from review_triage.providers.deepseek import DeepSeekProvider, DeepSeekProviderError


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SPLIT = ROOT / "artifacts/day2_gate_a/day2_source_cluster_split_proposal_v2.json"
DEFAULT_CORPUS = ROOT.parent / "项目二翻译测评" / "corpus_raw_forzen_v1.0.csv"
DEFAULT_PROMPT = ROOT / "prompts/day2_candidate_generation/prompt_candidate_translation_v2.md"
DEFAULT_CANDIDATES = ROOT / "artifacts/day2_gate_a/dev_candidate_translations_v2.json"
DEFAULT_MANIFEST = ROOT / "artifacts/day2_gate_a/candidate_generation_manifest_v2.json"
DEFAULT_PACKET_JSON = ROOT / "artifacts/day2_gate_a/dev_human_ground_truth_blind_v2.json"
DEFAULT_PACKET_CSV = ROOT / "artifacts/day2_gate_a/dev_human_ground_truth_blind_v2.csv"
PROMPT_ID = "candidate_translation_en_zh_cn_v2"
EXPECTED_PROVIDER = "deepseek"
EXPECTED_MODEL = "deepseek-v4-flash"


class CandidateTranslationOutput(BaseModel):
    """Strict translation-only provider payload."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    candidate_translation: str = Field(min_length=1)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def _render_prompt(prompt_path: Path, source_text: str) -> RenderedStructuredPrompt:
    raw = prompt_path.read_bytes()
    text = raw.decode("utf-8")
    prompt_hash = hashlib.sha256(raw).hexdigest()
    marker = "## SYSTEM PROMPT"
    user_marker = "## USER PROMPT"
    if marker not in text or user_marker not in text:
        raise ValueError("candidate prompt is missing SYSTEM/USER sections")
    system_prompt = text.split(marker, 1)[1].split("---", 1)[0].strip()
    user_template = text.split(user_marker, 1)[1].strip()
    if user_template.count("{source_text}") != 1:
        raise ValueError("candidate prompt must contain exactly one source_text placeholder")
    return RenderedStructuredPrompt(
        prompt_version=PROMPT_ID,
        prompt_path=prompt_path.resolve().relative_to(ROOT).as_posix(),
        prompt_hash=prompt_hash,
        system_prompt=system_prompt,
        user_prompt=user_template.format(source_text=source_text),
    )


def _development_case_ids(split: dict[str, Any]) -> list[str]:
    if split.get("status") != "FROZEN":
        raise ValueError("candidate generation requires a FROZEN split")
    naturalistic = split["partitions"]["DEVELOPMENT_NATURALISTIC"]["case_ids"]
    challenge = split["partitions"]["DEVELOPMENT_AGENT_CHALLENGE"]["case_ids"]
    case_ids = [*naturalistic, *challenge]
    if len(case_ids) != 24 or len(case_ids) != len(set(case_ids)):
        raise ValueError("frozen Development split must contain 24 unique cases")
    return case_ids


def _load_corpus(path: Path) -> dict[str, dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = [
            {
                (key or "").strip(" \t\r\n\ufeff"): value or ""
                for key, value in row.items()
            }
            for row in reader
        ]
    return {row["corpus_id"]: row for row in rows}


def _content_type_label(raw: str) -> str:
    return {
        "营销文案": "MARKETING",
        "客服话术": "CUSTOMER_SUPPORT",
        "UI文本": "UI",
    }[raw]


def _context(row: dict[str, str]) -> str:
    return f"Frozen source reference: {row['source_ref']}"


def _blank_human_fields() -> dict[str, Any]:
    return {
        "human_terminology_severity": None,
        "human_accuracy_severity": None,
        "human_locale_severity": None,
        "human_audience_severity": None,
        "human_final_disposition": None,
        "human_corrected_translation": None,
        "external_support_required_by_dimension": {
            "terminology": None,
            "accuracy": None,
            "locale": None,
            "audience": None,
        },
        "terminology_evidence_verdict": None,
        "human_notes": None,
    }


def _write_blind_packet(
    *,
    case_ids: list[str],
    corpus: dict[str, dict[str, str]],
    successful: dict[str, dict[str, Any]],
    packet_json: Path,
    packet_csv: Path,
    candidate_manifest_path: Path,
) -> None:
    cases = []
    for case_id in case_ids:
        row = corpus[case_id]
        cases.append(
            {
                "case_id": case_id,
                "source_text": row["source_text"],
                "candidate_translation": successful[case_id]["candidate_translation"],
                "content_type": _content_type_label(row["content_type"]),
                "brand_or_domain": row["source_ref"],
                "neutral_context_notes": _context(row),
                **_blank_human_fields(),
            }
        )
    packet = {
        "packet_id": "dev_human_ground_truth_blind_v2",
        "status": "READY_FOR_HUMAN_ANNOTATION",
        "review_mode": "EVAL_BLIND",
        "candidate_generation_executed": True,
        "human_ground_truth_populated": False,
        "candidate_manifest_path": candidate_manifest_path.resolve().relative_to(ROOT).as_posix(),
        "reviewer_visibility_rule": "Cases contain only source/candidate/context fields and blank human annotation fields. AI findings, risk, control output, evidence state, policy, route, and trajectory are forbidden.",
        "cases": cases,
    }
    _write_json(packet_json, packet)
    headers = [
        "case_id", "source_text", "candidate_translation", "content_type",
        "brand_or_domain", "neutral_context_notes", "human_terminology_severity",
        "human_accuracy_severity", "human_locale_severity", "human_audience_severity",
        "human_final_disposition", "human_corrected_translation",
        "external_support_required_terminology", "external_support_required_accuracy",
        "external_support_required_locale", "external_support_required_audience",
        "terminology_evidence_verdict", "human_notes",
    ]
    packet_csv.parent.mkdir(parents=True, exist_ok=True)
    with packet_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers)
        writer.writeheader()
        for item in cases:
            support = item["external_support_required_by_dimension"]
            writer.writerow({
                "case_id": item["case_id"], "source_text": item["source_text"],
                "candidate_translation": item["candidate_translation"],
                "content_type": item["content_type"], "brand_or_domain": item["brand_or_domain"],
                "neutral_context_notes": item["neutral_context_notes"],
                "human_terminology_severity": "", "human_accuracy_severity": "",
                "human_locale_severity": "", "human_audience_severity": "",
                "human_final_disposition": "", "human_corrected_translation": "",
                "external_support_required_terminology": support["terminology"] or "",
                "external_support_required_accuracy": support["accuracy"] or "",
                "external_support_required_locale": support["locale"] or "",
                "external_support_required_audience": support["audience"] or "",
                "terminology_evidence_verdict": "", "human_notes": "",
            })


def generate(
    *,
    env_file: Path,
    split_path: Path,
    corpus_path: Path,
    prompt_path: Path,
    candidates_path: Path,
    manifest_path: Path,
    packet_json: Path,
    packet_csv: Path,
    retry_failed: bool = False,
) -> dict[str, Any]:
    split = _load_json(split_path)
    case_ids = _development_case_ids(split)
    corpus = _load_corpus(corpus_path)
    missing = [case_id for case_id in case_ids if case_id not in corpus]
    if missing:
        raise ValueError(f"frozen corpus is missing Development cases: {missing}")
    rendered_probe = _render_prompt(prompt_path, corpus[case_ids[0]]["source_text"])
    previous = _load_json(candidates_path) if candidates_path.exists() else {}
    previous_records = {item["case_id"]: item for item in previous.get("candidates", [])}
    records: list[dict[str, Any]] = []
    run_id = str(uuid4())
    started_at = _utc_now()
    with DeepSeekProvider.from_env(env_file=env_file) as provider:
        metadata = provider.public_metadata
        if metadata["provider_name"] != EXPECTED_PROVIDER or metadata["model"] != EXPECTED_MODEL:
            raise ValueError("configured provider/model does not match frozen product decision")
        for case_id in case_ids:
            row = corpus[case_id]
            existing = previous_records.get(case_id)
            if existing and existing.get("status") == "SUCCESS":
                if existing.get("source_text") != row["source_text"]:
                    raise ValueError(f"existing candidate source mismatch for {case_id}")
                records.append(existing)
                continue
            if existing and not retry_failed:
                # A failed record remains fail-closed unless an operator starts
                # a separately authorized run with the same frozen prompt/model.
                records.append(existing)
                continue
            rendered = _render_prompt(prompt_path, row["source_text"])
            before = provider.public_metadata["api_request_count"]
            record: dict[str, Any] = {
                "case_id": case_id,
                "source_text": row["source_text"],
                "provider": metadata["provider_name"],
                "configured_model": metadata["model"],
                "prompt_id": rendered.prompt_version,
                "prompt_path": rendered.prompt_path,
                "prompt_hash_sha256": rendered.prompt_hash,
                "generation_run_id": run_id,
                "generated_at": _utc_now(),
            }
            if existing:
                record["attempt_history"] = [
                    *existing.get("attempt_history", []),
                    {key: value for key, value in existing.items() if key != "attempt_history"},
                ]
            try:
                output = provider.invoke_structured(
                    prompt_version=rendered.prompt_version,
                    payload={"source_text": row["source_text"]},
                    output_schema=CandidateTranslationOutput,
                    prompt=rendered,
                )
                record.update({
                    "candidate_translation": output["candidate_translation"],
                    "response_model": provider.model_version,
                    "api_request_count_for_case": provider.public_metadata["api_request_count"] - before,
                    "status": "SUCCESS",
                })
            except DeepSeekProviderError as error:
                record.update({
                    "candidate_translation": None,
                    "response_model": provider.model_version,
                    "api_request_count_for_case": provider.public_metadata["api_request_count"] - before,
                    "status": "FAILED_FAIL_CLOSED",
                    "error_code": error.code,
                    "error_message": str(error),
                })
            records.append(record)
            _write_json(candidates_path, {
                "artifact_id": "dev_candidate_translations_v2",
                "status": "IN_PROGRESS",
                "candidates": records,
            })
        final_metadata = provider.public_metadata
    success = [item for item in records if item["status"] == "SUCCESS"]
    failures = [item for item in records if item["status"] != "SUCCESS"]
    artifact = {
        "artifact_id": "dev_candidate_translations_v2",
        "status": "COMPLETE" if not failures else "FAILED_FAIL_CLOSED",
        "frozen_split_id": split["split_id"],
        "development_case_count": len(case_ids),
        "provider": EXPECTED_PROVIDER,
        "model": EXPECTED_MODEL,
        "prompt": {"prompt_id": rendered_probe.prompt_version, "path": rendered_probe.prompt_path, "sha256": rendered_probe.prompt_hash},
        "generation_run_id": run_id,
        "started_at": started_at,
        "completed_at": _utc_now(),
        "provider_public_metadata": final_metadata,
        "success_count": len(success),
        "failure_count": len(failures),
        "candidates": records,
    }
    _write_json(candidates_path, artifact)
    digest = hashlib.sha256(candidates_path.read_bytes()).hexdigest()
    manifest = {
        "manifest_id": "candidate_generation_manifest_v2",
        "status": artifact["status"],
        "frozen_split_id": split["split_id"],
        "candidate_artifact_path": candidates_path.resolve().relative_to(ROOT).as_posix(),
        "candidate_artifact_sha256": digest,
        "development_case_count": len(case_ids),
        "success_count": len(success),
        "failure_count": len(failures),
        "provider": EXPECTED_PROVIDER,
        "model": EXPECTED_MODEL,
        "prompt": artifact["prompt"],
        "retry_policy": "Existing DeepSeekProvider configured environment retry budget; no prompt/model-changing retry; unsuccessful case remains fail-closed.",
        "shared_candidate_across_abc": True,
        "candidate_regeneration_policy": "Successful candidate records are reused and never regenerated by this runner.",
        "generation_run_id": run_id,
        "created_at": _utc_now(),
    }
    _write_json(manifest_path, manifest)
    if not failures:
        successful = {item["case_id"]: item for item in success}
        _write_blind_packet(case_ids=case_ids, corpus=corpus, successful=successful, packet_json=packet_json, packet_csv=packet_csv, candidate_manifest_path=manifest_path)
    return {"status": artifact["status"], "success_count": len(success), "failure_count": len(failures), "candidate_artifact": str(candidates_path), "manifest": str(manifest_path), "packet_json": str(packet_json) if not failures else None, "packet_csv": str(packet_csv) if not failures else None}


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--retry-failed", action="store_true")
    arguments = parser.parse_args()
    result = generate(env_file=Path(arguments.env_file), split_path=DEFAULT_SPLIT, corpus_path=DEFAULT_CORPUS, prompt_path=DEFAULT_PROMPT, candidates_path=DEFAULT_CANDIDATES, manifest_path=DEFAULT_MANIFEST, packet_json=DEFAULT_PACKET_JSON, packet_csv=DEFAULT_PACKET_CSV, retry_failed=arguments.retry_failed)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["failure_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
