"""bin/lab-book: the session's ssh config, and a second invocation that extends the session."""

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from aiohttp.test_utils import TestServer

from labctl.broker import Broker
from labctl.broker_client import BrokerClient
from labctl.config import REPO_ROOT, BrokerConfig
from labctl.scheduler import Scheduler
from labctl.sessions import SessionHost

LAB_BOOK = REPO_ROOT / "bin" / "lab-book"
NAMES = ["device:sonos-1"]


@pytest.fixture
async def lab() -> AsyncIterator[tuple[str, Path]]:
    """Serve labd and a scheduler that signs certificates; return its URL and a home with a key.

    The home is short: macOS caps Unix socket paths at 104 bytes.
    """
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        home = Path(tmp)
        for name in ("ca", "user"):
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / name)], check=True
            )
        config = BrokerConfig(home / "labd.sock", home / "state.json", 1, 120, 0.2)
        labd = Broker(config, lambda: NAMES)
        await labd.start()
        broker = BrokerClient(config.socket, config.heartbeat_s)
        scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, host=_Host(), ca=home / "ca")
        try:
            async with TestServer(scheduler.app()) as server:
                yield str(server.make_url("/session").with_scheme("ws")), home
        finally:
            await labd.stop()


class _Host(SessionHost):
    """Session containers that exist only in memory."""

    def __init__(self) -> None:
        """Start without containers."""
        super().__init__("root@host", Path("key"))
        self.containers: set[int] = set()

    async def create(self, number: int, lease: str, names: Iterable[str] = ()) -> tuple[str, str]:
        """Record the container and return its address and host key."""
        self.containers.add(number)
        return f"10.50.0.{100 + number}", "ssh-ed25519 AAAAhostkey"

    async def destroy(self, number: int) -> None:
        """Forget the container."""
        self.containers.discard(number)

    async def existing(self) -> tuple[list[int], list[int]]:
        """Return the containers, and no HAOS VMs."""
        return sorted(self.containers), []


async def test_extend_through_the_holder(lab: tuple[str, Path]) -> None:
    """The holder extends its session for `--extend`, which prints the scheduler's answer.

    Its ssh config goes through the jump host. The holder keeps the renewed certificate, and
    removes its files when the session ends.
    """
    url, home = lab
    key = str(home / "user.pub")
    holder = await _lab_book(home, *NAMES, "--url", url, "--key", key, "--jump", "lab-control")
    try:
        ready = await _printed(holder, "ready")
        session = ready["session"]
        config = (home / ".ssh" / f"lab-{session}-config").read_text()
        proxy = next(line for line in config.splitlines() if "ProxyCommand" in line)
        assert "StrictHostKeyChecking=accept-new" in proxy
        assert proxy.endswith(" -W %h:%p lab-control")

        code, extended = await _extend(home, session, "30")
        assert (code, extended["type"], extended["ends"]) == (0, "extended", ready["ends"] + 1800)
        assert Path(extended["cert_file"]).read_text().startswith("ssh-ed25519-cert")
        both = await asyncio.gather(_extend(home, session, "30"), _extend(home, session, "30"))
        ends = sorted(message["ends"] for _, message in both)
        assert ends == [ready["ends"] + 3600, ready["ends"] + 5400]

        refused = {"type": "error", "error": "cannot extend: minutes must be above 0"}
        assert await _extend(home, session, "-1") == (1, refused)
        unheld = {"type": "error", "error": "no bin/lab-book on this machine holds nope"}
        assert await _extend(home, "nope", "30") == (1, unheld)

        holder.send_signal(signal.SIGINT)
        assert await asyncio.wait_for(holder.wait(), 5) == 0
        assert not list((home / ".ssh").glob(f"lab-{session}-*"))
    finally:
        if holder.returncode is None:
            holder.kill()


async def test_no_jump_host_books_nothing(lab: tuple[str, Path]) -> None:
    """On a loopback URL without --jump, bin/lab-book says why and books nothing."""
    url, home = lab
    book = await _lab_book(home, *NAMES, "--url", url, "--key", str(home / "user.pub"))
    out, _ = await asyncio.wait_for(book.communicate(), 5)
    error = json.loads(out)
    assert (book.returncode, error["type"]) == (1, "error")
    assert "give --jump or LAB_JUMP" in error["error"]
    assert not list((home / ".ssh").glob("lab-*"))


@pytest.mark.parametrize(
    ("url", "jump"),
    [
        ("wss://lab-marcel.music-assistant.io/session", "lab-marcel-ssh.music-assistant.io"),
        ("wss://lab-x.example.org:443/session", "lab-x-ssh.example.org"),
        ("ws://10.50.0.2:8470/session", "10.50.0.2"),
        ("ws://lab-control:8470/session", "lab-control"),
    ],
)
def test_jump_host_from_the_scheduler(url: str, jump: str) -> None:
    """The jump host follows from the scheduler's URL."""
    assert _module()._jump_host(url) == jump


@pytest.mark.parametrize(
    "url",
    [
        "ws://127.0.0.1:8470/session",
        "ws://localhost:18470/session",
        "ws://[::1]:8470/session",
        "wss://10.50.0.2/session",
        "wss://lab-marcel/session",
        "http://lab-control:8470/session",
        "ws:///session",
    ],
)
def test_no_jump_host_from_the_scheduler(url: str) -> None:
    """A URL that does not tell lab-control's ssh destination raises; a port forward says so."""
    with pytest.raises(RuntimeError, match="give --jump or LAB_JUMP") as raised:
        _module()._jump_host(url)
    forward = "port forward" in str(raised.value)
    assert forward == url.startswith(("ws://127.", "ws://localhost", "ws://[::1]"))


def _module() -> ModuleType:
    """Import bin/lab-book, which has no .py suffix."""
    loader = importlib.machinery.SourceFileLoader("lab_book", str(LAB_BOOK))
    spec = importlib.util.spec_from_loader("lab_book", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


async def _lab_book(home: Path, *args: str) -> asyncio.subprocess.Process:
    """Start bin/lab-book with `home` as its home directory and no jump host of the caller's."""
    env = {key: value for key, value in os.environ.items() if key != "LAB_JUMP"}
    return await asyncio.create_subprocess_exec(
        sys.executable,
        str(LAB_BOOK),
        *args,
        stdout=asyncio.subprocess.PIPE,
        env={**env, "HOME": str(home)},
    )


async def _printed(process: asyncio.subprocess.Process, kind: str) -> dict[str, Any]:
    """Return the next message of this type that bin/lab-book prints, within 5 s."""
    assert process.stdout is not None
    async with asyncio.timeout(5):
        while True:
            message: dict[str, Any] = json.loads(await process.stdout.readline())
            if message["type"] == kind:
                return message


async def _extend(home: Path, session: str, minutes: str) -> tuple[int | None, dict[str, Any]]:
    """Run `bin/lab-book --extend` and return its exit code and the message it printed."""
    process = await _lab_book(home, "--extend", session, minutes)
    out, _ = await asyncio.wait_for(process.communicate(), 5)
    return process.returncode, json.loads(out)
