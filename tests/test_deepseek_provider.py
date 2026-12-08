from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import httpx
from pydantic import BaseModel, ConfigDict

from review_triage.llm import RiskLLMOutput
from review_triage.prompts import RenderedStructuredPrompt
from review_triage.providers.deepseek import (
    DeepSeekConfig,
    DeepSeekConfigurationError,
    DeepSeekProvider,
    DeepSeekProviderError,
)


TEST_KEY = "unit-test-secret-that-must-never-appear"


class TinyOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool


def prompt() -> RenderedStructuredPrompt:
    return RenderedStructuredPrompt(
        prompt_version="test_prompt_v1",
        prompt_path="prompts/test_prompt.md",
        prompt_hash="0" * 64,
        system_prompt="Return JSON matching the requested schema.",
        user_prompt="Return {\"ok\": true} as JSON.",
    )


def response_payload(content: str, *, model: str = "deepseek-v4-flash") -> dict:
    return {
        "id": "test-response",
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}}],
    }


class DeepSeekProviderTests(unittest.TestCase):
    def config(self, **changes) -> DeepSeekConfig:
        values = {
            "api_key": TEST_KEY,
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-v4-flash",
            "timeout_seconds": 3,
            "max_retries": 2,
            "retry_backoff_seconds": 0,
            "max_tokens": 128,
        }
        values.update(changes)
        return DeepSeekConfig(**values)

    def test_json_mode_request_and_pydantic_validation(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["request"] = request
            return httpx.Response(
                200,
                json=response_payload('{"ok": true}', model="deepseek-v4-flash-202608"),
            )

        with DeepSeekProvider(
            self.config(), transport=httpx.MockTransport(handler)
        ) as provider:
            result = provider.invoke_structured(
                prompt_version="test_prompt_v1",
                payload={"must_not_be_used": TEST_KEY},
                output_schema=TinyOutput,
                prompt=prompt(),
            )
            metadata = provider.public_metadata

        request = captured["request"]
        body = json.loads(request.content)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(request.url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["messages"][0]["content"], prompt().system_prompt)
        self.assertEqual(body["messages"][1]["content"], prompt().user_prompt)
        self.assertNotIn("must_not_be_used", request.content.decode())
        self.assertEqual(provider.model_version, "deepseek-v4-flash-202608")
        self.assertEqual(metadata["provider_name"], "deepseek")
        self.assertEqual(metadata["api_request_count"], 1)
        self.assertNotIn("api_key", metadata)
        self.assertNotIn(TEST_KEY, repr(metadata))

    def test_missing_or_mismatched_prompt_is_rejected_before_network(self) -> None:
        calls = 0

        def handler(_: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500)

        with DeepSeekProvider(
            self.config(), transport=httpx.MockTransport(handler)
        ) as provider:
            with self.assertRaisesRegex(DeepSeekProviderError, "requires a versioned"):
                provider.invoke_structured(
                    prompt_version="test_prompt_v1",
                    payload={},
                    output_schema=TinyOutput,
                    prompt=None,
                )
            with self.assertRaisesRegex(DeepSeekProviderError, "does not match"):
                provider.invoke_structured(
                    prompt_version="different",
                    payload={},
                    output_schema=TinyOutput,
                    prompt=prompt(),
                )
        self.assertEqual(calls, 0)

    def test_rate_limit_retries_then_succeeds(self) -> None:
        statuses = [429, 503, 200]
        delays: list[float] = []

        def handler(_: httpx.Request) -> httpx.Response:
            status = statuses.pop(0)
            return (
                httpx.Response(status, headers={"Retry-After": "0"})
                if status != 200
                else httpx.Response(200, json=response_payload('{"ok": true}'))
            )

        with DeepSeekProvider(
            self.config(),
            transport=httpx.MockTransport(handler),
            sleeper=delays.append,
        ) as provider:
            result = provider.invoke_structured(
                prompt_version="test_prompt_v1",
                payload={},
                output_schema=TinyOutput,
                prompt=prompt(),
            )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(delays, [0.0, 0.0])

    def test_single_prose_free_json_fence_is_minimally_compatible(self) -> None:
        transport = httpx.MockTransport(
            lambda _: httpx.Response(
                200, json=response_payload('```json\n{"ok": true}\n```')
            )
        )
        with DeepSeekProvider(self.config(), transport=transport) as provider:
            result = provider.invoke_structured(
                prompt_version="test_prompt_v1",
                payload={},
                output_schema=TinyOutput,
                prompt=prompt(),
            )
        self.assertEqual(result, {"ok": True})

    def test_fenced_json_with_prose_still_fails_closed(self) -> None:
        transport = httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=response_payload(
                    'Here is the result:\n```json\n{"ok": true}\n```'
                ),
            )
        )
        with DeepSeekProvider(self.config(), transport=transport) as provider:
            with self.assertRaises(DeepSeekProviderError) as caught:
                provider.invoke_structured(
                    prompt_version="test_prompt_v1",
                    payload={},
                    output_schema=TinyOutput,
                    prompt=prompt(),
                )
        self.assertEqual(caught.exception.code, "PROVIDER_INVALID_JSON")

    def test_empty_content_uses_existing_retry_budget_then_succeeds(self) -> None:
        contents = ["", "", '{"ok": true}']
        delays: list[float] = []

        def handler(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=response_payload(contents.pop(0)))

        with DeepSeekProvider(
            self.config(),
            transport=httpx.MockTransport(handler),
            sleeper=delays.append,
        ) as provider:
            result = provider.invoke_structured(
                prompt_version="test_prompt_v1",
                payload={},
                output_schema=TinyOutput,
                prompt=prompt(),
            )
            metadata = provider.public_metadata
        self.assertEqual(result, {"ok": True})
        self.assertEqual(metadata["api_request_count"], 3)
        self.assertEqual(len(delays), 2)

    def test_empty_content_exhaustion_remains_explicit_failure(self) -> None:
        transport = httpx.MockTransport(
            lambda _: httpx.Response(200, json=response_payload(""))
        )
        with DeepSeekProvider(
            self.config(max_retries=1), transport=transport, sleeper=lambda _: None
        ) as provider:
            with self.assertRaises(DeepSeekProviderError) as caught:
                provider.invoke_structured(
                    prompt_version="test_prompt_v1",
                    payload={},
                    output_schema=TinyOutput,
                    prompt=prompt(),
                )
            metadata = provider.public_metadata
        self.assertEqual(caught.exception.code, "PROVIDER_EMPTY_CONTENT")
        self.assertEqual(metadata["api_request_count"], 2)

    def test_timeout_exhaustion_is_sanitized(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise httpx.ReadTimeout("timeout", request=request)

        with DeepSeekProvider(
            self.config(max_retries=1),
            transport=httpx.MockTransport(handler),
            sleeper=lambda _: None,
        ) as provider:
            with self.assertRaises(DeepSeekProviderError) as caught:
                provider.invoke_structured(
                    prompt_version="test_prompt_v1",
                    payload={},
                    output_schema=TinyOutput,
                    prompt=prompt(),
                )
        self.assertEqual(caught.exception.code, "PROVIDER_TIMEOUT")
        self.assertEqual(calls, 2)
        self.assertNotIn(TEST_KEY, str(caught.exception))

    def test_http_and_schema_errors_fail_closed_without_secret(self) -> None:
        for status, expected_code in ((401, "PROVIDER_AUTH_FAILURE"), (429, "PROVIDER_RATE_LIMIT")):
            with self.subTest(status=status):
                transport = httpx.MockTransport(
                    lambda _: httpx.Response(status, text=TEST_KEY)
                )
                with DeepSeekProvider(
                    self.config(max_retries=0), transport=transport
                ) as provider:
                    with self.assertRaises(DeepSeekProviderError) as caught:
                        provider.invoke_structured(
                            prompt_version="test_prompt_v1",
                            payload={},
                            output_schema=TinyOutput,
                            prompt=prompt(),
                        )
                self.assertEqual(caught.exception.code, expected_code)
                self.assertNotIn(TEST_KEY, str(caught.exception))

        for content, expected_code in (
            ("not-json", "PROVIDER_INVALID_JSON"),
            ('{"ok": true, "extra": 1}', "PROVIDER_SCHEMA_MISMATCH"),
            ("", "PROVIDER_EMPTY_CONTENT"),
        ):
            with self.subTest(content=content):
                transport = httpx.MockTransport(
                    lambda _, value=content: httpx.Response(
                        200, json=response_payload(value)
                    )
                )
                with DeepSeekProvider(self.config(), transport=transport) as provider:
                    with self.assertRaises(DeepSeekProviderError) as caught:
                        provider.invoke_structured(
                            prompt_version="test_prompt_v1",
                            payload={},
                            output_schema=TinyOutput,
                            prompt=prompt(),
                        )
                self.assertEqual(caught.exception.code, expected_code)
                if expected_code == "PROVIDER_SCHEMA_MISMATCH":
                    self.assertIn("extra_forbidden", str(caught.exception))
                    self.assertEqual(
                        provider.public_metadata["response_model"],
                        "deepseek-v4-flash",
                    )
                    self.assertNotIn(TEST_KEY, str(caught.exception))

    def test_risk_validator_messages_distinguish_fail_closed_branches(self) -> None:
        invalid_cases = (
            (
                {
                    "risk_level": "LOW",
                    "risk_factors": [],
                    "reason": "Low consequence.",
                    "clarification_question": "",
                },
                "context recovery fields are only valid for INSUFFICIENT_CONTEXT",
            ),
            (
                {
                    "risk_level": "INSUFFICIENT_CONTEXT",
                    "risk_factors": [],
                    "reason": "Business context is missing.",
                    "missing_context_fields": [],
                    "clarification_question": "Where will this copy appear?",
                },
                "INSUFFICIENT_CONTEXT requires missing_context_fields and "
                "clarification_question",
            ),
        )
        for payload, expected_message in invalid_cases:
            with self.subTest(expected_message=expected_message):
                content = json.dumps(payload)
                transport = httpx.MockTransport(
                    lambda _, value=content: httpx.Response(
                        200, json=response_payload(value)
                    )
                )
                with DeepSeekProvider(
                    self.config(max_retries=0), transport=transport
                ) as provider:
                    with self.assertRaises(DeepSeekProviderError) as caught:
                        provider.invoke_structured(
                            prompt_version="test_prompt_v1",
                            payload={},
                            output_schema=RiskLLMOutput,
                            prompt=prompt(),
                        )
                self.assertEqual(caught.exception.code, "PROVIDER_SCHEMA_MISMATCH")
                self.assertIn('"location": ""', str(caught.exception))
                self.assertIn('"type": "value_error"', str(caught.exception))
                self.assertIn(expected_message, str(caught.exception))
                self.assertNotIn(payload["reason"], str(caught.exception))

        valid_content = json.dumps(
            {
                "risk_level": "LOW",
                "risk_factors": [],
                "reason": "Low consequence.",
            }
        )
        transport = httpx.MockTransport(
            lambda _: httpx.Response(200, json=response_payload(valid_content))
        )
        with DeepSeekProvider(
            self.config(max_retries=0), transport=transport
        ) as provider:
            result = provider.invoke_structured(
                prompt_version="test_prompt_v1",
                payload={},
                output_schema=RiskLLMOutput,
                prompt=prompt(),
            )
        self.assertEqual(result["risk_level"], "LOW")
        self.assertEqual(result["missing_context_fields"], [])
        self.assertIsNone(result["clarification_question"])

    def test_env_loading_and_validation(self) -> None:
        env = {
            "DEEPSEEK_API_KEY": TEST_KEY,
            "DEEPSEEK_BASE_URL": "https://example.deepseek.test/v1",
            "DEEPSEEK_MODEL": "configured-model",
            "DEEPSEEK_TIMEOUT_SECONDS": "12.5",
            "DEEPSEEK_MAX_RETRIES": "4",
            "DEEPSEEK_RETRY_BACKOFF_SECONDS": "0.25",
            "DEEPSEEK_MAX_TOKENS": "2048",
        }
        with patch.dict(os.environ, env, clear=True):
            config = DeepSeekConfig.from_env(env_file=None)
        self.assertEqual(config.endpoint, "https://example.deepseek.test/v1/chat/completions")
        self.assertEqual(config.model, "configured-model")
        self.assertEqual(config.timeout_seconds, 12.5)
        self.assertEqual(config.max_retries, 4)
        self.assertNotIn(TEST_KEY, repr(config.public_metadata()))
        self.assertNotIn(TEST_KEY, repr(config))

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(DeepSeekConfigurationError, "required"):
                DeepSeekConfig.from_env(env_file=None)


if __name__ == "__main__":
    unittest.main()
