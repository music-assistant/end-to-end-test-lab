"""bin/lab-book: a second invocation extends the session that the first one holds."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestServer

from labctl.broker import Broker
from labctl.broker_client import BrokerClient
from labctl.config import REPO_ROOT, BrokerConfig
from labctl.scheduler import Scheduler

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
        scheduler = Scheduler(broker, lambda: NAMES, heartbeat_s=0.2, ca=home / "ca")
        try:
            async with TestServer(scheduler.app()) as server:
                yield str(server.make_url("/session").with_scheme("ws")), home
        finally:
            await labd.stop()


async def test_extend_through_the_holder(lab: tuple[str, Path]) -> None:
    """The holder extends its session for `--extend`, which prints the scheduler's answer.

    The holder keeps the renewed certificate, and removes its socket when the session ends.
    """
    url, home = lab
    holder = await _lab_book(home, *NAMES, "--url", url, "--key", str(home / "user.pub"))
    try:
        ready = await _printed(holder, "ready")
        session = ready["session"]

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
        assert not (home / ".ssh" / f"lab-{session}-control").exists()
    finally:
        if holder.returncode is None:
            holder.kill()


async def _lab_book(home: Path, *args: str) -> asyncio.subprocess.Process:
    """Start bin/lab-book with `home` as its home directory."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        str(LAB_BOOK),
        *args,
        stdout=asyncio.subprocess.PIPE,
        env={**os.environ, "HOME": str(home)},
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
