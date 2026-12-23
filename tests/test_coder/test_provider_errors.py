"""Provider refusals read from opencode's JSON error events.

``quota_402.jsonl`` is a capture of a real ``opencode run --format json`` call
against an empty subscription (ids replaced). The other events reuse that
captured envelope (``type=error`` / ``error.type`` / ``error.message`` /
``error.response.body``) with the type, status and sentence varied.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from ninja_coder.driver import NinjaResult
from ninja_coder.provider_errors import (
    ProviderErrorKind,
    last_meaningful_lines,
    parse_provider_error,
    sanitize_message,
)
from ninja_coder.strategies.opencode_strategy import OpenCodeStrategy
from ninja_coder.tools import is_model_side_error, provider_error_info


FIXTURE = Path(__file__).parent.parent / "fixtures" / "opencode" / "quota_402.jsonl"
STEP_START = '{"type":"step_start","part":{"type":"step-start"}}'


def error_event(error_type: str, message: str, status: int | None, **body_extra: object) -> str:
    body = {"type": "error", "status": status, "message": message, **body_extra}
    return json.dumps(
        {
            "type": "error",
            "error": {
                "type": error_type,
                "message": message,
                "response": {"body": json.dumps(body)},
            },
        }
    )


def parse(stdout: str, stderr: str = "", exit_code: int = 1):
    return OpenCodeStrategy("opencode", SimpleNamespace(openai_api_key=None)).parse_output(
        stdout, stderr, exit_code
    )


def test_captured_quota_event_is_typed() -> None:
    error = parse_provider_error(FIXTURE.read_text())
    assert error is not None
    assert error.kind is ProviderErrorKind.quota_exhausted
    assert error.status == 402
    assert "limit is used up" in error.message
    assert "balance is empty" in error.message
    assert "wrk_" not in error.message
    assert not error.retryable


def test_captured_quota_result_is_not_retried_or_fallback() -> None:
    result = parse(FIXTURE.read_text())
    assert not result.success
    assert not result.retryable_error
    assert result.summary.startswith("❌ Provider quota used up.")
    assert "limit is used up" in result.summary
    assert result.provider_error is not None

    ninja = NinjaResult(
        success=False,
        summary=result.summary,
        notes=result.notes,
        stdout=FIXTURE.read_text(),
        aider_error_detected=result.retryable_error,
        provider_error=result.provider_error,
    )
    # "quota" appears in the text, yet a quota refusal must not pick a fallback model.
    assert is_model_side_error(ninja) is False
    info = provider_error_info(ninja)
    assert info is not None
    assert info.kind == "quota_exhausted"
    assert info.status == 402
    assert info.retryable is False


def test_quota_error_with_exit_zero_still_fails() -> None:
    result = parse(FIXTURE.read_text(), exit_code=0)
    assert not result.success


@pytest.mark.parametrize(
    ("error_type", "message", "status", "kind", "retryable"),
    [
        (
            "provider.quota",
            "Usage limit reached. Resets in 3 hours.",
            429,
            ProviderErrorKind.quota_exhausted,
            False,
        ),
        (
            "provider.credits",
            "Insufficient credits, add balance.",
            402,
            ProviderErrorKind.credits_empty,
            False,
        ),
        (
            "provider.auth",
            "Unauthorized: please log in.",
            401,
            ProviderErrorKind.not_signed_in,
            False,
        ),
        ("provider.model", "Model foo/bar not found", 404, ProviderErrorKind.unknown_model, False),
        ("provider.rate_limit", "Too many requests", 429, ProviderErrorKind.rate_limited, True),
        (
            "provider.unavailable",
            "Service temporarily unavailable",
            503,
            ProviderErrorKind.provider_unavailable,
            True,
        ),
        ("provider.weird", "something odd happened", 418, ProviderErrorKind.other, False),
    ],
)
def test_kinds(error_type, message, status, kind, retryable) -> None:
    out = "\n".join([STEP_START, error_event(error_type, message, status)])
    error = parse_provider_error(out)
    assert error is not None
    assert error.kind is kind
    assert error.retryable is retryable
    result = parse(out)
    assert not result.success
    assert result.retryable_error is retryable
    assert message.split(".")[0].rstrip(".") in result.summary


def test_reset_time_from_sentence_and_body() -> None:
    sentence = parse_provider_error(
        error_event("provider.quota", "Limit used up. Resets in 3 hours.", 429)
    )
    assert sentence is not None and sentence.reset_at == "3 hours"
    body = parse_provider_error(
        error_event("provider.quota", "Limit used up", 429, resetAt="2026-12-24T00:00:00Z")
    )
    assert body is not None and body.reset_at == "2026-12-24T00:00:00Z"
    assert (
        "2026-12-24"
        in parse(
            error_event("provider.quota", "Limit used up", 429, resetAt="2026-12-24T00:00:00Z")
        ).notes
    )


def test_message_is_cleaned_of_keys_and_payloads() -> None:
    dirty = (
        "Bad key sk-abcdefghijklmnop1234 with Bearer abcdefgh12345678 and "
        "api_key=hunter2hunter2 see https://example.com/console/wrk_ABC123/billing?x=1 " + "z" * 500
    )
    clean = sanitize_message(dirty)
    for leaked in ("sk-abcdef", "abcdefgh12345678", "hunter2", "wrk_ABC123", "/billing"):
        assert leaked not in clean
    assert "https://example.com" in clean
    assert len(clean) <= 300


def test_last_error_event_wins_and_non_json_ignored() -> None:
    out = "\n".join(
        [
            "garbage {",
            error_event("provider.rate_limit", "Too many requests", 429),
            error_event("provider.quota", "Limit used up", 402),
        ]
    )
    error = parse_provider_error(out)
    assert error is not None and error.kind is ProviderErrorKind.quota_exhausted


def test_unknown_failure_shows_last_lines_not_bare_task_failed() -> None:
    result = parse(
        STEP_START, stderr="warming up\nfatal: cannot open session store\nexiting\n", exit_code=2
    )
    assert not result.success
    assert result.summary != "❌ Task failed"
    assert "cannot open session store" in result.summary
    assert "exit 2" in result.summary


def test_unknown_failure_without_output_names_exit_code() -> None:
    result = parse("", "", exit_code=3)
    assert "exit 3" in result.summary
    assert "no error output" in result.summary


def test_last_meaningful_lines_skips_json_events() -> None:
    assert last_meaningful_lines(STEP_START + "\nplain line\n" + STEP_START, "") == "plain line"


def test_successful_run_carries_no_error() -> None:
    result = parse(STEP_START, exit_code=0)
    assert result.provider_error is None
