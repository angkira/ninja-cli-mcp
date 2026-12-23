"""Every coder task tool, sync and submit/poll, carries the typed provider error.

Spawns the real ninja-coder MCP server over stdio with a stub ``opencode`` that
prints the captured 402 event and exits 1 (no provider is ever contacted).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp import types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "opencode" / "quota_402.jsonl"
STEP = {"id": "s1", "title": "step", "task": "add a hello function"}
SIMPLE = {"task": "add a hello function"}
SEQUENTIAL = {"task": "plan", "steps": [STEP]}
PARALLEL = {"task": "plan", "steps": [STEP], "complexity": "simple"}
MULTI = {"task": "add a hello function"}
SYNC_TOOLS = [
    ("coder_simple_task", SIMPLE),
    ("coder_execute_plan_sequential", SEQUENTIAL),
    ("coder_execute_plan_parallel", PARALLEL),
    ("coder_multi_agent_task", MULTI),
]
SUBMIT_TOOLS = [
    ("coder_submit_simple", SIMPLE),
    ("coder_submit_sequential", SEQUENTIAL),
    ("coder_submit_parallel", PARALLEL),
]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "T")
    (path / "a.py").write_text("x = 1\n")
    _git(path, "add", "a.py")
    _git(path, "commit", "-qm", "init")
    return path


@asynccontextmanager
async def _session(tmp_path: Path) -> AsyncIterator[ClientSession]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "opencode"
    stub.write_text(f"#!/bin/sh\necho x >> {tmp_path}/calls\ncat {FIXTURE}\nexit 1\n")
    stub.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "NINJA_CODE_BIN": str(stub),
        "NINJA_CODER_MODEL": "opencode-go/deepseek-v4.1-flash",
        "NINJA_TASKS_DB": str(tmp_path / "tasks.db"),
        "NINJA_LOG_LEVEL": "WARNING",
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "ninja_coder.server"],
        env=env,
        cwd=str(tmp_path),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            yield client


def _payload(result: types.CallToolResult) -> dict[str, Any]:
    block = result.content[0]
    assert isinstance(block, types.TextContent)
    return json.loads(block.text)


def _assert_quota(payload: dict[str, Any]) -> None:
    error = payload["error"]
    assert error["kind"] == "quota_exhausted"
    assert error["status"] == 402
    assert error["retryable"] is False
    assert "limit is used up" in error["message"]
    assert "wrk_" not in json.dumps(payload)


@pytest.mark.parametrize(("tool", "args"), SYNC_TOOLS)
async def test_sync_tool_carries_typed_error(
    tmp_path: Path, repo: Path, tool: str, args: dict[str, Any]
) -> None:
    async with _session(tmp_path) as session:
        result = await session.call_tool(tool, {**args, "repo_root": str(repo)})
    _assert_quota(_payload(result))
    # A quota refusal is not retried and does not switch to another model.
    assert (tmp_path / "calls").read_text().count("x") == 1


@pytest.mark.parametrize(("tool", "args"), SUBMIT_TOOLS)
async def test_job_result_carries_typed_error(
    tmp_path: Path, repo: Path, tool: str, args: dict[str, Any]
) -> None:
    async with _session(tmp_path) as session:
        handle = _payload(await session.call_tool(tool, {**args, "repo_root": str(repo)}))
        job_id = handle["job_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = _payload(await session.call_tool("coder_job_status", {"job_id": job_id}))
            if status["status"] != "working":
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("job did not finish")
        result = _payload(await session.call_tool("coder_job_result", {"job_id": job_id}))
    _assert_quota(result)
