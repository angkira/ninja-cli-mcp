"""
Aider CLI strategy implementation.

This module implements the CLI strategy for Aider, migrating all Aider-specific
logic from the original NinjaDriver implementation.
"""

from __future__ import annotations

import os
import re
import signal
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ninja_coder.strategies.base import (
    CLICapabilities,
    CLICommandResult,
    ParsedResult,
    subprocess_env,
)
from ninja_common.defaults import FALLBACK_CODER_MODELS
from ninja_common.logging_utils import get_logger
from ninja_common.path_utils import ensure_internal_dirs, safe_join


if TYPE_CHECKING:
    from ninja_coder.driver import NinjaConfig

logger = get_logger(__name__)


#: Matches a genuine HTTP 401 authentication marker in context, so a bare token
#: count (e.g. ``"total_tokens": 40123``) can never be mistaken for auth failure.
#: Covers ``status":401`` / ``status': 401``, ``error: 401``, ``HTTP 401`` /
#: ``HTTP/1.1 401``, ``401 Unauthorized``, ``Unauthorized (401)`` /
#: ``Unauthorized: 401``, and ``Unauthorized`` within a few words of a
#: standalone ``401``.
AUTH_401_PATTERN: str = (
    r"(?:"
    r"(?:status|error)['\"]?\s*[:=]\s*401\b"
    r"|HTTP(?:[/ ]1\.[01])?\s*401\b"
    r"|401\s+Unauthorized\b"
    r"|Unauthorized\s*[:(]\s*401\b"
    r"|Unauthorized\W+(?:\w+\W+){0,3}401\b"
    r"|401\b\W+(?:\w+\W+){0,3}Unauthorized"
    r")"
)
_AUTH_401_RE = re.compile(AUTH_401_PATTERN, re.IGNORECASE)
_AUTH_MARKERS: tuple[str, ...] = ("AuthenticationError", "User not found")


def _signal_failure(exit_code: int) -> ParsedResult:
    """Build a killed-by-signal failure result for a negative *exit_code*."""
    try:
        signal_name = signal.Signals(-exit_code).name
    except ValueError:
        signal_name = f"SIG{-exit_code}"
    message = f"Process killed by {signal_name} (exit code {exit_code})"
    return ParsedResult(
        success=False,
        summary=f"❌ {message}",
        notes=message,
        touched_paths=[],
        retryable_error=False,
    )


def _is_auth_failure(text: str) -> bool:
    """Whether *text* contains a genuine authentication-failure marker."""
    return any(marker in text for marker in _AUTH_MARKERS) or _AUTH_401_RE.search(text) is not None


class AiderStrategy:
    """Strategy for Aider CLI tool.

    This strategy encapsulates all Aider-specific logic including:
    - Command building with OpenRouter integration
    - Provider preference via YAML settings
    - Comprehensive error detection (13 patterns)
    - Timeout configuration
    """

    def __init__(self, bin_path: str, config: NinjaConfig):
        """Initialize Aider strategy.

        Args:
            bin_path: Path to the Aider binary.
            config: Ninja configuration object.
        """
        self.bin_path = bin_path
        self.config = config
        self._capabilities = CLICapabilities(
            supports_streaming=True,
            supports_file_context=True,
            supports_model_routing=True,  # via OpenRouter
            supports_native_zai=False,
            max_context_files=50,
            preferred_task_types=["sequential", "quick"],
        )

    @property
    def name(self) -> str:
        """CLI tool name."""
        return "aider"

    @property
    def capabilities(self) -> CLICapabilities:
        """Return capabilities of Aider CLI."""
        return self._capabilities

    def build_command(
        self,
        prompt: str,
        repo_root: str,
        file_paths: list[str] | None = None,
        model: str | None = None,
        additional_flags: dict[str, Any] | None = None,
        session_id: str | None = None,
        continue_last: bool = False,
        task_type: str = "quick",
    ) -> CLICommandResult:
        """Build Aider command with OpenRouter integration.

        Args:
            prompt: The instruction prompt.
            repo_root: Repository root path.
            file_paths: List of files to include in context.
            model: Model to use (if None, use configured default).
            additional_flags: Additional CLI-specific flags (unused for Aider).
            session_id: Session ID to continue (unused for Aider).
            continue_last: Continue last session (unused for Aider).
            task_type: Type of task ('quick', 'sequential_plan', 'parallel_plan').

        Returns:
            CLICommandResult with command, env, and metadata.

        Raises:
            ValueError: If no API key is configured.
        """
        model_name = model or self.config.model

        # Provider prefix: default to opencode-go unless the model already has one
        provider = os.environ.get("NINJA_CODER_OPENCODE_PROVIDER", "opencode-go")
        prefixed_model = model_name if "/" in model_name else f"{provider}/{model_name}"
        cmd = [
            self.bin_path,
            "--yes",  # Auto-accept changes
            "--no-auto-commits",  # Don't auto-commit (let user decide)
            "--no-git",  # Disable git operations (prevents hangs)
            "--no-pretty",  # Disable pretty output (prevents buffering issues)
            "--no-stream",  # Disable streaming (cleaner output)
            "--no-suggest-shell-commands",  # Don't suggest shell commands
            "--no-check-update",  # Don't check for updates
            "--model",
            prefixed_model,
        ]

        # For plan execution tasks, add architect mode
        if task_type in ("sequential_plan", "parallel_plan"):
            cmd.append("--architect")

        # Add OpenRouter provider preferences if configured
        provider_order = os.environ.get("NINJA_OPENROUTER_PROVIDERS")
        if provider_order:
            # Create model settings file with provider preferences
            try:
                import yaml
            except ImportError:
                logger.warning("pyyaml not installed, provider preferences disabled")
            else:
                dirs = ensure_internal_dirs(repo_root)
                settings_file = safe_join(dirs["tasks"], "model_settings.yml")

                providers = [p.strip() for p in provider_order.split(",")]
                settings = [
                    {
                        "name": prefixed_model,
                        "extra_params": {
                            "provider": {
                                "order": providers,
                                "allow_fallbacks": False,
                            }
                        },
                    }
                ]

                with open(settings_file, "w") as f:
                    yaml.dump(settings, f)

                cmd.extend(["--model-settings-file", str(settings_file)])
                logger.info(f"Using OpenRouter provider order: {providers}")

        # IMPORTANT: Explicitly pass API key to override aider's cached key
        # Aider caches keys in ~/.aider*/oauth-keys.env and might use that instead
        # Use --api-key openrouter=KEY format (not --openai-api-key which doesn't work for OpenRouter)
        if not self.config.openai_api_key:
            raise ValueError(
                "No API key configured! Set OPENROUTER_API_KEY in ~/.ninja-mcp.env or environment. "
                "Without an API key, aider will hang waiting for interactive input."
            )
        cmd.extend(
            [
                "--api-key",
                f"openrouter={self.config.openai_api_key}",  # Force our OpenRouter key
            ]
        )

        # Add conservative limits to avoid incomplete responses
        # Timeout is configurable via NINJA_AIDER_TIMEOUT env var (default 300s = 5 minutes)
        aider_timeout = os.environ.get("NINJA_AIDER_TIMEOUT", "300")
        cmd.extend(
            [
                "--max-chat-history-tokens",
                "8000",  # Limit context to avoid token limits
                "--timeout",
                aider_timeout,  # API call timeout (configurable)
            ]
        )

        # Add file paths for aider to edit (critical for aider to know what to modify)
        if file_paths:
            for file_path in file_paths:
                # Use --file to add files to aider's context
                cmd.extend(["--file", file_path])

        # Note: No shlex.quote needed - subprocess with list args doesn't use shell
        cmd.extend(["--message", prompt])

        # Build environment (inherit current environment)
        env = subprocess_env(api_key=self.config.openai_api_key)

        return CLICommandResult(
            command=cmd,
            env=env,
            working_dir=Path(repo_root),
            metadata={
                "timeout": int(aider_timeout),
                "max_context_tokens": 8000,
                "model": model_name,
            },
        )

    def parse_output(
        self,
        stdout: str,
        stderr: str,
        exit_code: int,
        repo_root: str | None = None,
    ) -> ParsedResult:
        """Parse Aider output with comprehensive error detection.

        Args:
            stdout: Standard output from Aider execution.
            stderr: Standard error from Aider execution.
            exit_code: Exit code from Aider execution.
            repo_root: Repository root path (optional, used for file verification).

        Returns:
            ParsedResult with success status, summary, and file changes.
        """
        success = exit_code == 0
        combined_output = stdout + "\n" + stderr

        # A negative exit code means the process was killed by a signal (e.g. an
        # external timeout or cancellation delivered SIGTERM/SIGKILL). That is
        # neither an auth nor an API failure, and it must never be retried:
        # retrying a killed run could duplicate side effects. Return immediately
        # and skip the substring scan below so token counts containing "401" or
        # unrelated "timeout" text cannot misclassify it.
        if exit_code is not None and exit_code < 0:
            return _signal_failure(exit_code)

        # A genuine auth marker is a failure even when the CLI exited 0.
        auth_failure = _is_auth_failure(combined_output)
        if auth_failure:
            success = False

        # ENHANCED: Detect aider-specific errors even with exit_code=0
        aider_error_patterns = [
            # Authentication and authorization errors (HIGH PRIORITY)
            r"AuthenticationError",
            r"authentication\s+failed",
            r"User\s+not\s+found",
            r"Unauthorized",
            AUTH_401_PATTERN,
            r"403\s+Forbidden",
            r"invalid\s+api\s+key",
            r"api\s+key.*?(not\s+found|invalid|missing)",
            # Credit and billing errors (HIGH PRIORITY)
            r"insufficient\s+credits",
            r"requires\s+more\s+credits",
            r"can\s+only\s+afford",
            r"credit\s+limit",
            r"billing\s+error",
            r"payment\s+required",
            # General API errors (HIGH PRIORITY)
            r"APIError",
            r"OpenrouterException",
            r"litellm\..*?Error",
            r"API\s+request\s+failed",
            # Summarization failures (most common)
            r"summarization\s+failed",
            r"summarizer\s+.*?\s+failed",
            r"cannot\s+schedule\s+new\s+futures\s+after\s+shutdown",
            r"unexpectedly\s+failed\s+for\s+all\s+models",
            # Threading/async errors (often fatal but hidden)
            r"thread\s+.*?\s+error",
            r"event\s+loop\s+.*?\s+closed",
            r"event\s+loop\s+is\s+closed",
            # Model response errors
            r"incomplete\s+response",
            r"response\s+.*?\s+truncated",
            # File operation errors
            r"failed\s+to\s+(write|create|modify)",
            r"permission\s+denied.*?(writing|creating|modifying)",
            # Git errors (when --no-git might not work)
            r"git\s+.*?\s+error",
            r"repository\s+.*?\s+error",
        ]

        aider_error_detected = False
        aider_error_msg = ""

        for pattern in aider_error_patterns:
            match = re.search(pattern, combined_output, re.IGNORECASE)
            if match:
                aider_error_detected = True
                # Extract context around the error (80 chars before/after for context)
                start = max(0, match.start() - 80)
                end = min(len(combined_output), match.end() + 80)
                aider_error_msg = combined_output[start:end].strip()
                # Clean up extra whitespace
                aider_error_msg = " ".join(aider_error_msg.split())
                break

        # Override success if aider error detected
        if aider_error_detected:
            success = False
            logger.warning(
                f"Aider internal error detected despite exit_code={exit_code}: {aider_error_msg[:150]}"
            )

        # Extract file changes (what was modified)
        suspected_paths: list[str] = []
        file_patterns = [
            # Aider-specific patterns (most reliable)
            r"Applied edit to\s+([^\s]+)",  # "Applied edit to storage.py"
            r"Added\s+([^\s]+)\s+to the chat",  # "Added models.py to the chat"
            r"Create[d]?\s+([^\s]+\.[\w]+)",  # "Created file.py" or "Create file.py"
            # Generic patterns
            r"(?:wrote|created|modified|updated|edited)\s+['\"]?([^\s'\"]+)['\"]?",
            r"(?:writing|creating|modifying|updating|editing)\s+['\"]?([^\s'\"]+)['\"]?",
            r"file:\s*['\"]?([^\s'\"]+)['\"]?",
        ]
        for pattern in file_patterns:
            matches = re.findall(pattern, combined_output, re.IGNORECASE)
            for match in matches:
                # Filter to only actual file paths (must have extension or path separator)
                if match and ("/" in match or "." in match) and not match.endswith("."):
                    suspected_paths.append(match)

        # Deduplicate paths
        suspected_paths = list(set(suspected_paths))

        # FIX: File system verification to prevent false negatives
        # Regex patterns can fail to match all CLI output formats, so we verify
        # files actually exist on disk and fall back to filesystem scanning
        # Only perform verification if repo_root is provided
        if repo_root:
            verified_paths: list[str] = []
            for path in suspected_paths:
                full_path = Path(repo_root) / path
                try:
                    if full_path.exists():
                        verified_paths.append(path)
                    else:
                        logger.warning(f"Path mentioned in output but not found: {path}")
                except (OSError, ValueError) as e:
                    logger.warning(f"Error checking path {path}: {e}")

            suspected_paths = verified_paths

            # If regex found nothing and task succeeded, scan for recent file changes
            # This fallback catches files when regex pattern matching fails
            if not suspected_paths and success:
                cutoff_time = time.time() - 60  # Files modified in last 60 seconds
                recent_files: list[str] = []
                try:
                    for root, dirs, files in os.walk(repo_root):
                        # Skip hidden directories (including .git, .cache, etc.)
                        dirs[:] = [d for d in dirs if not d.startswith(".")]
                        for file in files:
                            file_path = Path(root) / file
                            try:
                                if file_path.stat().st_mtime > cutoff_time:
                                    recent_files.append(str(file_path.relative_to(repo_root)))
                            except (OSError, ValueError):
                                # Skip files we can't stat (permission errors, etc.)
                                continue

                    if recent_files:
                        suspected_paths = recent_files[:10]  # Limit to 10 most recent
                        logger.info(
                            f"Detected {len(recent_files)} recently modified files via filesystem scan"
                        )
                except Exception as e:
                    logger.warning(f"Filesystem scan failed: {e}")

        # DEBUG: Log parsed paths
        if suspected_paths:
            logger.info(f"✓ Detected {len(suspected_paths)} modified files: {suspected_paths}")
        else:
            logger.warning(f"⚠️ No files detected in output (length: {len(combined_output)})")

        # Build CONCISE summary (no code, just what happened)
        if success:
            if suspected_paths:
                file_count = len(suspected_paths)
                file_list = ", ".join(suspected_paths[:5])  # Max 5 files in summary
                if file_count > 5:
                    file_list += f" and {file_count - 5} more"
                summary = f"✅ Modified {file_count} file(s): {file_list}"
            else:
                summary = "✅ Task completed successfully"
        else:
            summary = "❌ Task failed"

        # Extract brief notes (error messages, warnings) - keep it SHORT
        notes = ""
        if not success:
            killed_by_signal = exit_code is not None and exit_code < 0
            # Priority 0: Authentication and credit errors (most critical).
            # Never fires for a signal-killed process (belt-and-braces; the
            # early return above already handles it).
            if not killed_by_signal and auth_failure:
                notes = "❌ Authentication failed. Check OPENROUTER_API_KEY in ~/.ninja-mcp.env or verify account status."
                summary = "❌ Authentication error"
            elif any(
                pattern in combined_output
                for pattern in ["insufficient credits", "requires more credits", "can only afford"]
            ):
                notes = "💰 Insufficient credits. Add credits at https://openrouter.ai/settings/keys or reduce max_tokens."
                summary = "❌ Insufficient credits"
            # Priority 1: Aider-specific errors
            elif aider_error_detected:
                notes = f"🔧 Aider internal error: {aider_error_msg[:200]}"
                summary = "❌ Aider failed with internal error (retryable)"
            # Priority 2: Other errors from stderr
            elif stderr:
                # Extract just the error message, not full stack traces
                error_lines = [line.strip() for line in stderr.split("\n") if line.strip()]
                # Look for common error indicators
                for line in error_lines[-10:]:  # Last 10 lines only
                    lower = line.lower()
                    if any(
                        indicator in lower
                        for indicator in ["error:", "failed:", "exception:", "traceback"]
                    ):
                        notes = line[:200]  # Max 200 chars
                        break

                if not notes and error_lines:
                    notes = error_lines[-1][:200]  # Last line, max 200 chars

            # Detect specific OpenRouter/API errors
            if "finish_reason" in combined_output.lower():
                notes = "⚠️ Incomplete API response (token limit or timeout). Try smaller context or different model."

            # Detect invalid model ID errors
            if (
                "is not a valid model" in combined_output.lower()
                or "model not found" in combined_output.lower()
            ):
                model_match = re.search(
                    r"['\"]?([a-z]+/[a-z0-9._-]+)['\"]?\s+is not a valid",
                    combined_output,
                    re.IGNORECASE,
                )
                bad_model = model_match.group(1) if model_match else self.config.model
                fallbacks = ", ".join(FALLBACK_CODER_MODELS[:3])
                notes = f"❌ Invalid model ID: {bad_model}. Try: {fallbacks}"
                summary = f"❌ Model '{bad_model}' not found on OpenRouter"

            # Detect API key errors (backward compatibility)
            if "api key" in combined_output.lower() and (
                "not found" in combined_output.lower() or "invalid" in combined_output.lower()
            ):
                notes = "❌ OpenRouter API key missing or invalid. Set OPENROUTER_API_KEY in ~/.ninja-mcp.env"
                summary = "❌ API key error"

        # Final validation: If we claim success but no files were touched, it's suspicious
        # This catches cases where the CLI exits with 0 but didn't actually do anything
        # NOTE: This only triggers if BOTH regex pattern matching AND filesystem scan found nothing
        no_changes_inferred = False
        if success and not suspected_paths and len(combined_output) > 100:
            # Check if output suggests files should have been created/modified
            action_keywords = ["write", "creat", "modif", "updat", "edit", "add", "implement"]
            has_action_intent = any(
                keyword in combined_output.lower() for keyword in action_keywords
            )

            # If there was intent to modify files but none were touched (neither via
            # regex patterns nor filesystem scan), mark as failure
            if has_action_intent:
                success = False
                no_changes_inferred = True
                summary = "⚠️ Task completed but no files were modified"
                notes = (
                    "CLI exited successfully but no file changes detected. Check logs for details."
                )
                logger.warning("Suspicious success: exit_code=0 but no files touched")

        return ParsedResult(
            no_changes_inferred=no_changes_inferred,
            success=success,
            summary=summary,
            notes=notes,
            touched_paths=suspected_paths,
            retryable_error=aider_error_detected and not auth_failure,
        )

    def should_retry(
        self,
        stdout: str,
        stderr: str,
        exit_code: int,
    ) -> bool:
        """Determine if Aider execution should be retried.

        Args:
            stdout: Standard output from execution.
            stderr: Standard error from execution.
            exit_code: Exit code from execution.

        Returns:
            True if the error is retryable (aider-specific error), False otherwise.
        """
        result = self.parse_output(stdout, stderr, exit_code, repo_root=None)
        return result.retryable_error

    def get_timeout(self, task_type: str) -> int:
        """Get timeout for Aider based on task type.

        Args:
            task_type: Type of task ('quick', 'sequential', 'parallel').

        Returns:
            Timeout in seconds.
        """
        base_timeout = int(os.environ.get("NINJA_AIDER_TIMEOUT", "300"))

        base_task_type = task_type.removesuffix("_plan")

        # Parallel tasks may need more time (multiple API calls)
        if base_task_type == "parallel":
            return base_timeout * 2

        return base_timeout
