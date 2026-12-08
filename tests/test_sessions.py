"""The host's lab-session helper over ssh."""

import os
import time
from pathlib import Path

import pytest

from labctl import sessions
from labctl.sessions import SessionHost, SessionHostError


async def test_hanging_helper_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A helper call that hangs fails after its timeout, and its ssh is killed."""
    pid_file = tmp_path / "ssh.pid"
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(sessions, "TIMEOUT_S", 0.5)

    started = time.monotonic()
    with pytest.raises(SessionHostError, match="destroy 1 timed out"):
        await SessionHost("root@host", tmp_path / "key").destroy(1)
    assert time.monotonic() - started < 5
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


async def test_existing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The helper's list gives the session containers and the HAOS VMs apart."""
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/sh\nprintf '1\\n3\\nhaos:1\\n'\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    assert await SessionHost("root@host", tmp_path / "key").existing() == ([1, 3], [1])
