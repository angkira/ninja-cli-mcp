"""Regression: "no file changes detected" must defer to git in worktree runs.

Jobs on ``ninja/*`` branches were reported failed ("CLI exited successfully but
no file changes detected") although the branch held the complete work, because
success was decided from CLI *text* output instead of the branch diff.
"""

from __future__ import annotations

from ninja_coder.driver import _reconcile_with_git
from ninja_coder.strategies.base import ParsedResult
from ninja_coder.strategies.opencode_strategy import OpenCodeStrategy

_HEURISTIC_NOTE = "CLI exited successfully but no file changes detected. Check logs for details."


def _heuristic_failure() -> ParsedResult:
    return ParsedResult(
        success=False,
        summary="⚠️ Task completed but no files were modified",
        notes=_HEURISTIC_NOTE,
        retryable_error=True,
        no_changes_inferred=True,
    )


def test_branch_with_commits_overrides_text_heuristic() -> None:
    success, summary, notes, retryable = _reconcile_with_git(
        _heuristic_failure(), ["src/a.py", "src/b.py"], 0, "agent output"
    )
    assert success is True
    assert "Modified 2 file(s)" in summary
    assert "no file changes" not in notes
    assert retryable is False


def test_no_git_changes_stays_failed_and_surfaces_agent_output() -> None:
    success, _summary, notes, _retryable = _reconcile_with_git(
        _heuristic_failure(), [], 0, "I could not find the file src/missing.py"
    )
    assert success is False
    assert "src/missing.py" in notes


def test_git_unavailable_keeps_parser_verdict() -> None:
    success, _summary, notes, _retryable = _reconcile_with_git(
        _heuristic_failure(), None, 0, "out"
    )
    assert success is False
    assert notes == _HEURISTIC_NOTE


def test_real_failure_is_never_upgraded_by_git() -> None:
    auth = ParsedResult(success=False, summary="❌ Authentication error", notes="auth failed")
    success, summary, notes, _ = _reconcile_with_git(auth, ["x.py"], 0, "out")
    assert (success, summary, notes) == (False, "❌ Authentication error", "auth failed")


def test_nonzero_exit_is_never_upgraded_by_git() -> None:
    success, *_ = _reconcile_with_git(_heuristic_failure(), ["x.py"], 1, "out")
    assert success is False


def test_opencode_parser_flags_text_only_inference(tmp_path) -> None:  # type: ignore[no-untyped-def]
    strategy = OpenCodeStrategy.__new__(OpenCodeStrategy)
    stdout = "I will now update the module and implement the feature as requested. " * 5
    parsed = strategy.parse_output(stdout, "", 0, repo_root=None)
    assert parsed.success is False
    assert parsed.no_changes_inferred is True
