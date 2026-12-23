"""
Base protocol and models for CLI strategy pattern.

This module defines the interface that all CLI strategies must implement,
along with shared data models used across strategies.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol


if TYPE_CHECKING:
    from pathlib import Path

    from ninja_coder.provider_errors import ProviderError


#: Provider API-key env vars that must never be inherited by a spawned CLI from
#: the host environment (stale/foreign keys). Ninja injects only its own
#: resolved key, when it has one.
_SECRET_ENV_NAMES: frozenset[str] = frozenset(
    {
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "PERPLEXITY_API_KEY",
        "ZAI_API_KEY",
        "GROQ_API_KEY",
        "DEEPSEEK_API_KEY",
        "MISTRAL_API_KEY",
        "GOOGLE_API_KEY",
        "SERPER_API_KEY",
    }
)


def subprocess_env(
    *, api_key: str | None = None, extra: dict[str, str] | None = None
) -> dict[str, str]:
    """Build the environment for a spawned coding CLI.

    Starts from the host environment but strips any inherited provider API keys,
    so a stale key in the parent shell can neither leak into nor shadow the
    child. When ``api_key`` is given (ninja's own key from the encrypted store)
    it is exported for the child; when it is empty, the operator's own auth is
    used (OpenCode auth.json, Codex/ChatGPT login, Claude auth, …).

    Args:
        api_key: Ninja's resolved provider key, or empty/None to defer to the
            operator's own authentication.
        extra: Additional environment variables (e.g. ``XDG_CONFIG_HOME``).

    Returns:
        Environment mapping for the subprocess.
    """
    env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV_NAMES}
    if api_key:
        env["OPENROUTER_API_KEY"] = api_key
        env["OPENAI_API_KEY"] = api_key
    if extra:
        env.update(extra)
    return env


@dataclass
class CLICapabilities:
    """Capabilities of a CLI tool."""

    supports_streaming: bool
    """Whether the CLI supports streaming output."""

    supports_file_context: bool
    """Whether the CLI supports explicit file context."""

    supports_model_routing: bool
    """Whether the CLI supports model routing/selection."""

    supports_native_zai: bool
    """Whether the CLI has native z.ai support."""

    supports_dialogue_mode: bool = False
    """Whether the CLI supports persistent dialogue sessions across multiple steps."""

    max_context_files: int = 50
    """Maximum number of files that can be in context."""

    preferred_task_types: list[str] = field(default_factory=list)
    """Preferred task types for this CLI (e.g., ['parallel', 'sequential', 'quick'])."""


@dataclass
class CLICommandResult:
    """Result from building a CLI command."""

    command: list[str]
    """The command to execute as a list of arguments."""

    env: dict[str, str]
    """Environment variables for the command."""

    working_dir: Path
    """Working directory path for command execution."""

    metadata: dict[str, Any] = field(default_factory=dict)
    """CLI-specific metadata (timeouts, flags, etc.)."""


@dataclass
class ParsedResult:
    """Parsed result from CLI output."""

    success: bool
    """Whether the task completed successfully."""

    summary: str
    """Brief summary of what was done."""

    notes: str
    """Additional notes or warnings."""

    touched_paths: list[str] = field(default_factory=list)
    """File paths that were likely modified."""

    retryable_error: bool = False
    """Whether the error is retryable."""

    session_id: str | None = None
    """OpenCode session ID extracted from output (if available)."""

    provider_error: ProviderError | None = None
    """Typed provider refusal (quota, credits, auth, ...) read from the CLI's
    JSON error events, when there was one."""

    no_changes_inferred: bool = False
    """True when ``success`` was downgraded only because the *text* output
    named no touched files (exit code 0, no auth/API error). Output-text
    parsing cannot see edits the agent made through tools it did not echo, so
    callers that can ask git (worktree runs) must treat this as advisory and
    override it when the branch actually has changes."""


class CLIStrategy(Protocol):
    """Protocol defining the interface for CLI strategies.

    All CLI implementations (Aider, OpenCode, etc.) must implement this interface.
    """

    @property
    def name(self) -> str:
        """CLI tool name (e.g., 'aider', 'opencode')."""
        ...

    @property
    def capabilities(self) -> CLICapabilities:
        """Return capabilities of this CLI."""
        ...

    def build_command(
        self,
        prompt: str,
        repo_root: str,
        file_paths: list[str] | None = None,
        model: str | None = None,
        additional_flags: dict[str, Any] | None = None,
        session_id: str | None = None,
        continue_last: bool = False,
    ) -> CLICommandResult:
        """Build command for executing this CLI.

        Args:
            prompt: The instruction prompt for the CLI.
            repo_root: Repository root path.
            file_paths: List of files to include in context.
            model: Model to use (if None, use configured default).
            additional_flags: CLI-specific flags and options.
            session_id: Session ID to continue (OpenCode-specific).
            continue_last: Continue last session (OpenCode-specific).

        Returns:
            CLICommandResult with command, env, and metadata.
        """
        ...

    def parse_output(
        self,
        stdout: str,
        stderr: str,
        exit_code: int,
        repo_root: str | None = None,
    ) -> ParsedResult:
        """Parse CLI output to extract results.

        Args:
            stdout: Standard output from CLI execution.
            stderr: Standard error from CLI execution.
            exit_code: Exit code from CLI execution.
            repo_root: Repository root path (optional, used for file verification).

        Returns:
            ParsedResult with success status, summary, and file changes.
        """
        ...

    def should_retry(
        self,
        stdout: str,
        stderr: str,
        exit_code: int,
    ) -> bool:
        """Determine if execution should be retried.

        Args:
            stdout: Standard output from CLI execution.
            stderr: Standard error from CLI execution.
            exit_code: Exit code from CLI execution.

        Returns:
            True if the error is retryable, False otherwise.
        """
        ...

    def get_timeout(self, task_type: str) -> int:
        """Get recommended timeout for task type.

        Args:
            task_type: Type of task ('quick', 'sequential', 'parallel').

        Returns:
            Timeout in seconds.
        """
        ...
