"""`kill -USR1` must dump all thread stacks to stderr without stopping the server."""

from __future__ import annotations

import subprocess
import sys
import time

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


def test_sigusr1_dumps_stacks_and_process_survives() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", _SCRIPT],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "READY"
        proc.send_signal(10)  # SIGUSR1
        time.sleep(1.0)
        assert proc.poll() is None, "SIGUSR1 must not terminate the server"
    finally:
        proc.terminate()
        _, err = proc.communicate(timeout=10)
    assert "most recent call first" in err
