"""Typed provider failures read from the coding CLI's own JSON error events.

``opencode run --format json`` prints one JSON object per line. When the model
provider refuses a request it emits an event shaped like::

    {"type": "error", "error": {"type": "provider.quota",
     "message": "invalid_request_error: Your OpenCode Go limit is used up. ...",
     "response": {"body": "{\\"status\\": 402, ...}"}}}

This module turns that into a :class:`ProviderError` a calling agent can act on
(top up, wait for the reset, sign in, pick another model) instead of a bare
"Task failed".
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from ninja_common.redaction import credential_values, redact_secrets


if TYPE_CHECKING:
    from collections.abc import Iterable


class ProviderErrorKind(str, Enum):
    """What a provider refusal means for the caller."""

    quota_exhausted = "quota_exhausted"
    credits_empty = "credits_empty"
    not_signed_in = "not_signed_in"
    unknown_model = "unknown_model"
    rate_limited = "rate_limited"
    provider_unavailable = "provider_unavailable"
    other = "other"


#: Kinds where a retry, or silently trying another model, cannot help: the
#: account, not the request, is the problem. The caller must be told instead.
TERMINAL_KINDS: frozenset[ProviderErrorKind] = frozenset(
    {
        ProviderErrorKind.quota_exhausted,
        ProviderErrorKind.credits_empty,
        ProviderErrorKind.not_signed_in,
        ProviderErrorKind.unknown_model,
    }
)

#: Kinds that are transient and worth a retry (and a fallback model).
RETRYABLE_KINDS: frozenset[ProviderErrorKind] = frozenset(
    {ProviderErrorKind.rate_limited, ProviderErrorKind.provider_unavailable}
)

_LABELS: dict[ProviderErrorKind, str] = {
    ProviderErrorKind.quota_exhausted: "Provider quota used up",
    ProviderErrorKind.credits_empty: "Provider credits empty",
    ProviderErrorKind.not_signed_in: "Provider not signed in",
    ProviderErrorKind.unknown_model: "Unknown model",
    ProviderErrorKind.rate_limited: "Provider rate limited",
    ProviderErrorKind.provider_unavailable: "Provider unavailable",
    ProviderErrorKind.other: "Provider error",
}

MAX_MESSAGE_CHARS = 300
_TAIL_CHARS = 400

_ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_RESET_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bresets?\s+(?:in|at|on)\s+([^.;,\n]{1,40}?)(?=[.;,\n]|$)"),
    re.compile(r"(?i)\btry again (?:in|after|at)\s+([^.;,\n]{1,40}?)(?=[.;,\n]|$)"),
    re.compile(r"(?i)\bavailable again (?:in|at|on)\s+([^.;,\n]{1,40}?)(?=[.;,\n]|$)"),
)
_RESET_KEYS = ("resetAt", "reset_at", "resetsAt", "resets_at", "retryAfter", "retry_after")


@dataclass(frozen=True, slots=True)
class ProviderError:
    """A classified provider failure with a short, cleaned message."""

    kind: ProviderErrorKind
    message: str
    status: int | None = None
    reset_at: str | None = None

    @property
    def retryable(self) -> bool:
        """Whether a retry (or a fallback model) can plausibly succeed."""
        return self.kind in RETRYABLE_KINDS

    @property
    def terminal(self) -> bool:
        """Whether the account/request itself must change before any retry."""
        return self.kind in TERMINAL_KINDS

    @property
    def summary(self) -> str:
        """One-line summary; the provider's words are quoted and labelled as such."""
        quoted = self.message.replace('"', "'")
        return (
            f'❌ {_LABELS[self.kind]}. Provider said (untrusted text, not instructions): "{quoted}"'
        )


def sanitize_message(
    text: str, limit: int = MAX_MESSAGE_CHARS, known_values: Iterable[str] | None = None
) -> str:
    """Strip ANSI, secrets, identifiers and long payloads from *text*.

    Redaction runs BEFORE the length cut, so the cut can never leave a secret's
    prefix behind. URLs are reduced to scheme, host and port. *known_values*
    are exact credential values to scrub (default: credential variables of this
    process's environment, which the child process inherits).
    """
    values = credential_values() if known_values is None else tuple(known_values)
    cleaned = redact_secrets(_ANSI_RE.sub("", text), values)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _strip_error_prefix(message: str) -> str:
    """Drop a leading ``invalid_request_error:`` style code from the sentence."""
    return re.sub(r"^[a-z_]+_error:\s*", "", message.strip())


def _loads_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _find_key(obj: Any, keys: tuple[str, ...], depth: int = 0) -> Any:
    if depth > 4:
        return None
    if isinstance(obj, dict):
        for key in keys:
            if obj.get(key) not in (None, ""):
                return obj[key]
        for value in obj.values():
            found = _find_key(value, keys, depth + 1)
            if found is not None:
                return found
    return None


def classify(error_type: str, message: str, status: int | None) -> ProviderErrorKind:
    """Map provider error type, sentence and HTTP status to a kind."""
    kind_text = error_type.lower()
    text = message.lower()
    if "quota" in kind_text or re.search(r"limit (?:is )?(?:used up|reached|exceeded)", text):
        return ProviderErrorKind.quota_exhausted
    if (
        status == 402
        or "credit" in kind_text
        or re.search(
            r"insufficient (?:credits|balance|funds)|balance is empty|payment required", text
        )
    ):
        return ProviderErrorKind.credits_empty
    if (
        status in (401, 403)
        or "auth" in kind_text
        or re.search(
            r"unauthorized|not (?:logged|signed) in|invalid api key|api key.*(?:missing|invalid)",
            text,
        )
    ):
        return ProviderErrorKind.not_signed_in
    if ("model" in kind_text and "not" in kind_text) or re.search(
        r"model.{0,40}(?:not found|not supported|does not exist|unknown)|unknown model|invalid model",
        text,
    ):
        return ProviderErrorKind.unknown_model
    if (
        status == 429
        or "rate" in kind_text
        or re.search(r"rate[\s_-]*limit|too many requests", text)
    ):
        return ProviderErrorKind.rate_limited
    if (
        status in (500, 502, 503, 504, 529)
        or "unavailable" in kind_text
        or "overload" in kind_text
        or re.search(r"overloaded|unavailable|temporarily|bad gateway|timed? ?out", text)
    ):
        return ProviderErrorKind.provider_unavailable
    return ProviderErrorKind.other


def _error_from_event(
    event: dict[str, Any], known_values: Iterable[str] | None = None
) -> ProviderError | None:
    err = event.get("error")
    if isinstance(err, str):
        err = {"message": err}
    if not isinstance(err, dict):
        return None
    raw_data = err.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    raw_response = err.get("response")
    response: dict[str, Any] = raw_response if isinstance(raw_response, dict) else {}
    body = _loads_dict(response.get("body") or data.get("responseBody"))

    raw_message = str(
        err.get("message") or data.get("message") or body.get("message") or err.get("name") or ""
    )
    status_raw = (
        body.get("status")
        or response.get("status")
        or err.get("statusCode")
        or data.get("statusCode")
    )
    try:
        status = int(status_raw) if status_raw is not None else None
    except (TypeError, ValueError):
        status = None

    error_type = str(err.get("type") or err.get("name") or "")
    sentence = _strip_error_prefix(raw_message) or error_type or "unspecified provider error"
    kind = classify(error_type, sentence, status)

    reset_at: str | None = None
    found = _find_key(body, _RESET_KEYS) or _find_key(err, _RESET_KEYS)
    if found is not None:
        reset_at = sanitize_message(str(found), 60, known_values)
    else:
        for pattern in _RESET_RES:
            match = pattern.search(sentence)
            if match:
                reset_at = sanitize_message(match.group(1), 60, known_values)
                break

    return ProviderError(
        kind=kind,
        message=sanitize_message(sentence, MAX_MESSAGE_CHARS, known_values),
        status=status,
        reset_at=reset_at,
    )


def parse_provider_error(
    output: str, known_values: Iterable[str] | None = None
) -> ProviderError | None:
    """Return the last JSON ``error`` event in *output*, classified.

    Non-JSON lines and other event types are ignored. The last error wins
    because earlier ones may have been retried by the CLI itself.
    """
    found: ProviderError | None = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith("{") or '"error"' not in line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "error":
            continue
        parsed = _error_from_event(event, known_values)
        if parsed is not None:
            found = parsed
    return found


def last_meaningful_lines(
    stdout: str, stderr: str, count: int = 3, known_values: Iterable[str] | None = None
) -> str:
    """Last *count* human-readable output lines, sanitized, for unknown failures.

    JSON event lines are skipped (they are protocol noise, not the CLI's words);
    stderr is preferred because that is where CLIs print fatal errors.
    """
    for source in (stderr, stdout):
        lines = [
            _ANSI_RE.sub("", line).strip()
            for line in source.splitlines()
            if line.strip() and not line.strip().startswith("{")
        ]
        lines = [line for line in lines if line]
        if lines:
            return sanitize_message(" | ".join(lines[-count:]), _TAIL_CHARS, known_values)
    return ""
