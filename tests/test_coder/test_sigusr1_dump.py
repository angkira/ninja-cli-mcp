"""`kill -USR1` must dump all thread stacks to stderr without stopping the server."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time

import pytest


_SCRIPT = """
import sys
from unittest import mock
import ninja_coder.server as srv
sys.argv = ["ninja-coder"]
def fake_main_stdio():
    import time
    print("READY", flush=True)
    time.sleep(30)
    return None
with mock.patch.object(srv.asyncio, "run", lambda coro: (coro.close(), fake_main_stdio())):
    srv.run()
"""

#: faulthandler's traceback header; its presence proves the handler ran.
_DUMP_MARKER = b"most recent call first"
#: Upper bound for the dump to reach stderr; generous for loaded CI runners.
_DUMP_TIMEOUT_SECONDS = 10.0


def _read_until(proc: subprocess.Popen[bytes], marker: bytes, timeout: float) -> bytes:
    """Read *proc*'s stderr until *marker* appears; fail on EOF or *timeout*."""
    assert proc.stderr is not None
    fd = proc.stderr.fileno()
    deadline = time.monotonic() + timeout
    received = b""
    while marker not in received:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"no {marker!r} on stderr within {timeout}s: {received!r}")
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            raise AssertionError(
                f"stderr closed before {marker!r} (returncode={proc.poll()}): {received!r}"
            )
        received += chunk
    return received


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="SIGUSR1 is POSIX-only")
def test_sigusr1_dumps_stacks_and_process_survives() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", _SCRIPT],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        # READY is printed from inside the (patched) event loop, i.e. after
        # run() has installed the SIGUSR1 handler.
        assert proc.stdout.readline().strip() == b"READY"
        # Use the platform's number: SIGUSR1 is 10 on Linux but 30 on macOS,
        # where 10 is SIGBUS.
        proc.send_signal(signal.SIGUSR1)
        _read_until(proc, _DUMP_MARKER, _DUMP_TIMEOUT_SECONDS)
        assert proc.poll() is None, "SIGUSR1 must not terminate the server"
    finally:
        proc.terminate()
        proc.communicate(timeout=10)
