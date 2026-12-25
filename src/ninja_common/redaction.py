"""One secret-redaction function for text that leaves a process boundary.

Used for provider error sentences, the last output lines of failed runs, task
logs and agent command output. It removes, in this order:

1. the exact values of credential variables handed to (or inherited by) the
   child process, wherever they appear;
2. URL userinfo of any scheme and ``Authorization`` header values;
3. ``name = value`` / ``"name": "value"`` pairs whose name looks like a
   credential (also prefixed names such as ``OPENCODE_API_KEY``);
4. well-known key formats and long opaque tokens;
5. email addresses.

Callers redact BEFORE they shorten text, so a length cut can never leave the
prefix of a secret behind.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


MARKER = "[redacted]"

#: Environment variable names whose values are credentials.
_CREDENTIAL_NAME_RE = re.compile(
    r"(?i)(?:api[_-]?key|apikey|token|secret|passw(?:or)?d|passwd|credential|authorization|private[_-]?key|access[_-]?key)"
)
#: Values shorter than this are not treated as secrets (``1``, ``true``, ``dev``).
MIN_SECRET_LEN = 8

_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>)]+")
_URL_HOST_RE = re.compile(r"\[[0-9A-Fa-f:.]+\]|[^/:?#\s]+")
_URL_PORT_RE = re.compile(r":(\d{1,5})(?![\w])")

_CRED_NAME = (
    r"[\w.-]*(?:api[ _-]?key|apikey|token|secret|passw(?:or)?d|passwd|pwd|credential|"
    r"private[_-]?key|access[_-]?key|authorization|key)[\w.-]*"
)
_VALUE = r"""(?!\[(?:redacted|REDACTED))(?:"(?:[^"\\]|\\.)*"|'[^']*'|[^\s,;&}\])]+)"""

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization-style headers carry a scheme word then the credential.
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization)(\"?'?\s*[:=]\s*)(?:(?:basic|bearer|token|digest|negotiate)\s+)?"
            r"[^\s,;\"']+"
        ),
        rf"\1: {MARKER}",
    ),
    (re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), f"Bearer {MARKER}"),
    # userinfo without a scheme: user:pass@host
    (re.compile(r"\b[\w.-]+:[^\s@/:]{3,}@(?=[\w.-]+)"), f"{MARKER}@"),
    # PEM private keys
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S
        ),
        MARKER,
    ),
    # Well-known formats.
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), MARKER),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"), MARKER),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), MARKER),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), MARKER),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), MARKER),
    (re.compile(r"\b(?:hf|npm|pypi|rk|pk)[-_][A-Za-z0-9_-]{20,}"), MARKER),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"), MARKER),
    (re.compile(r"\bwrk_[A-Za-z0-9]+"), MARKER),
    (re.compile(r"\b(?:key|tok|tkn)[-_][A-Za-z0-9_-]{12,}"), MARKER),
    # name=value, "name": "value", x-api-key: value, OPENCODE_API_KEY=value.
    (
        re.compile(rf"""(?i)(?P<q>["']?)(?P<name>{_CRED_NAME})(?P=q)\s*[:=]\s*{_VALUE}"""),
        rf"\g<name>={MARKER}",
    ),
    # Long opaque runs (hex digests, base64 blobs, session ids).
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), MARKER),
    (re.compile(r"\b[A-Za-z0-9_+/=-]{40,}"), MARKER),
    # Legacy shapes kept from the former per-module helpers.
    (re.compile(r"(?i)(api[_-]key[a-zA-Z0-9]{10,})"), MARKER),
    (re.compile(r"(?i)(token[a-zA-Z0-9]{10,})"), MARKER),
    (re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})"), "[REDACTED_EMAIL]"),
)


def credential_values(
    env: Mapping[str, str] | None = None, extra: Iterable[str | None] = ()
) -> tuple[str, ...]:
    """Exact credential values to scrub: credential-named env values plus *extra*.

    Args:
        env: Environment to scan (default: this process's, which the child
            environment is derived from).
        extra: Further known secrets, e.g. the API key injected into the child.

    Returns:
        Distinct values, longest first, each at least ``MIN_SECRET_LEN`` long.
    """
    source = os.environ if env is None else env
    values = {v for k, v in source.items() if v and _CREDENTIAL_NAME_RE.search(k)}
    values.update(v for v in extra if isinstance(v, str) and v)
    return tuple(sorted((v for v in values if len(v) >= MIN_SECRET_LEN), key=len, reverse=True))


def url_origin(url: str) -> str:
    """Reduce *url* to ``scheme://host[:port]``; ``[url]`` when it cannot be parsed.

    Userinfo (anything up to the last ``@``), path, query and fragment are
    dropped, for every scheme.
    """
    scheme, sep, rest = url.partition("://")
    if not sep or not scheme:
        return "[url]"
    if "@" in rest:
        rest = rest.rsplit("@", 1)[1]
    host_match = _URL_HOST_RE.match(rest)
    if host_match is None:
        return "[url]"
    host = host_match.group(0)
    tail = rest[host_match.end() :]
    port = _URL_PORT_RE.match(tail)
    origin = f"{scheme.lower()}://{host.lower()}"
    return f"{origin}:{port.group(1)}" if port else origin


def redact_secrets(text: str, known_values: Iterable[str] = ()) -> str:
    """Remove secrets from *text* (see module docstring). Never raises."""
    redacted = text
    for value in sorted({v for v in known_values if v}, key=len, reverse=True):
        redacted = redacted.replace(value, MARKER)
    redacted = _URL_RE.sub(lambda m: url_origin(m.group(0)), redacted)
    for pattern, replacement in _PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted
