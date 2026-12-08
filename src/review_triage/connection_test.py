"""One-call DeepSeek connection check using the frozen Control Prompt artifact."""

from __future__ import annotations

import json
import sqlite3
from argparse import ArgumentParser
from pathlib import Path
from uuid import uuid4

from review_triage.llm import PostEvalControlLLMOutput
from review_triage.prompts import PostEvalControlPromptLoader
from review_triage.providers.deepseek import DeepSeekProvider
from review_triage.schemas import (
    AccuracyDetails,
    AudienceDetails,
    BaselineTerminologyDetails,
    LocaleDetails,
    PostEvalControlClassifierInput,
    PostEvalControlDimensionInput,
    PostEvalControlReviewCaseInput,
)


def minimal_control_input() -> PostEvalControlClassifierInput:
    """A synthetic connectivity fixture, not a Development Set case."""

    return PostEvalControlClassifierInput(
        review_case=PostEvalControlReviewCaseInput(
            source_text="Continue",
            translation_text="继续",
            content_type="UI",
        ),
        dimension_evaluations=[
            PostEvalControlDimensionInput(
                dimension="TERMINOLOGY",
                severity="Neutral",
                q1="No terminology issue identified in the supplied text.",
                q2="No issue cost identified.",
                notes="Synthetic connection-test judgment.",
                model_reported_sources=[],
                dimension_specific=BaselineTerminologyDetails(term_type=None),
            ),
            PostEvalControlDimensionInput(
                dimension="ACCURACY",
                severity="Neutral",
                q1="The translation preserves the source instruction.",
                q2="No accuracy cost identified.",
                notes="Synthetic connection-test judgment.",
                model_reported_sources=[],
                dimension_specific=AccuracyDetails(
                    adjacent_correction=None, boundary_risk=None
                ),
            ),
            PostEvalControlDimensionInput(
                dimension="LOCALE",
                severity="Neutral",
                q1="No locale convention issue identified.",
                q2="No locale cost identified.",
                notes="Synthetic connection-test judgment.",
                model_reported_sources=[],
                dimension_specific=LocaleDetails(
                    locale_element=None, boundary_risk=None
                ),
            ),
            PostEvalControlDimensionInput(
                dimension="AUDIENCE",
                severity="Neutral",
                q1="The concise wording is appropriate for a UI control.",
                q2="No audience cost identified.",
                notes="Synthetic connection-test judgment.",
                model_reported_sources=[],
                dimension_specific=AudienceDetails(audience_element=None),
            ),
        ],
    )


def run_connection_test(
    *,
    env_file: str | Path = ".env",
    audit_database: str | Path = "runtime/deepseek_connection.sqlite3",
) -> dict[str, object]:
    request = minimal_control_input().model_dump(mode="json")
    rendered = PostEvalControlPromptLoader().render(request)
    audit_path = Path(audit_database)
    audit_path.parent.mkdir(parents=True, exist_ok=True)

    with DeepSeekProvider.from_env(env_file=env_file) as provider:
        provider.invoke_structured(
            prompt_version=rendered.prompt_version,
            payload=request,
            output_schema=PostEvalControlLLMOutput,
            prompt=rendered,
        )
        metadata = provider.public_metadata

    connection_test_id = str(uuid4())
    with sqlite3.connect(audit_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS provider_connection_tests (
                connection_test_id TEXT PRIMARY KEY,
                provider_name TEXT NOT NULL,
                configured_model TEXT NOT NULL,
                response_model TEXT,
                prompt_version TEXT NOT NULL,
                prompt_path TEXT NOT NULL,
                prompt_hash TEXT NOT NULL,
                structured_output_mode TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        values = (
            connection_test_id,
            metadata["provider_name"],
            metadata["model"],
            metadata["response_model"],
            rendered.prompt_version,
            rendered.prompt_path,
            rendered.prompt_hash,
            metadata["structured_output_mode"],
            "PASSED",
        )
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(provider_connection_tests)"
            )
        }
        if "output_json" in columns:
            # Compatibility with the first local connection-test schema. Do not
            # persist model content; only record that schema validation passed.
            connection.execute(
                """
                INSERT INTO provider_connection_tests (
                    connection_test_id, provider_name, configured_model,
                    response_model, prompt_version, prompt_path, prompt_hash,
                    structured_output_mode, status, output_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*values, "SCHEMA_VALIDATED"),
            )
        else:
            connection.execute(
                """
                INSERT INTO provider_connection_tests (
                    connection_test_id, provider_name, configured_model,
                    response_model, prompt_version, prompt_path, prompt_hash,
                    structured_output_mode, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )

    return {
        "connection_test_id": connection_test_id,
        "status": "PASSED",
        "provider_name": metadata["provider_name"],
        "configured_model": metadata["model"],
        "response_model": metadata["response_model"],
        "prompt_version": rendered.prompt_version,
        "prompt_path": rendered.prompt_path,
        "prompt_hash": rendered.prompt_hash,
        "structured_output_mode": metadata["structured_output_mode"],
        "audit_database": audit_path.as_posix(),
    }


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument(
        "--audit-database", default="runtime/deepseek_connection.sqlite3"
    )
    arguments = parser.parse_args()
    result = run_connection_test(
        env_file=arguments.env_file,
        audit_database=arguments.audit_database,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
