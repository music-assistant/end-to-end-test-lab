"""Session containers on the bench host, and the ssh certificates that open them.

The host's `lab-session` helper (deploy/v2/lab-session) clones and destroys session containers.
The scheduler reaches it over ssh with a key that may run nothing else.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path


class SessionHostError(Exception):
    """The host's lab-session helper failed."""


class SessionHost:
    """The host's lab-session helper, over ssh."""

    def __init__(self, target: str, key: Path) -> None:
        """Reach the helper as `target` (user@host) with the private `key`."""
        self._target = target
        self._key = key

    async def create(self, number: int, lease: str) -> tuple[str, str]:
        """Clone and start session container `number` for the lease; return address and host key."""
        out = await self._run("create", str(number), lease)
        # its last two lines; pct may print before them
        address, host_key = out.strip().splitlines()[-2:]
        return address, host_key

    async def destroy(self, number: int) -> None:
        """Stop and destroy session container `number`; a missing one is fine."""
        await self._run("destroy", str(number))

    async def numbers(self) -> list[int]:
        """Return the numbers of the session containers that exist."""
        return [int(line) for line in (await self._run("list")).split()]

    async def _run(self, *args: str) -> str:
        """Run the helper with these arguments and return its output."""
        proc = await asyncio.create_subprocess_exec(
            "ssh",
            "-i",
            str(self._key),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=15",
            self._target,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            msg = f"lab-session {' '.join(args)} failed: {err.decode().strip()}"
            raise SessionHostError(msg)
        return out.decode()


async def sign_key(
    ca: Path, public_key: str, identity: str, principals: list[str], until: float
) -> str:
    """Return an ssh certificate for `public_key`, signed by `ca`, valid until `until`.

    Raises ValueError when ssh-keygen rejects the key.
    """
    seconds = max(1, int(until - time.time()))
    with tempfile.TemporaryDirectory() as tmp:
        key = Path(tmp) / "key.pub"
        key.write_text(public_key.strip() + "\n")
        proc = await asyncio.create_subprocess_exec(
            "ssh-keygen",
            "-q",
            "-s",
            str(ca),
            "-I",
            identity,
            "-n",
            ",".join(principals),
            # a few minutes back, for clocks that differ
            "-V",
            f"-5m:+{seconds}s",
            str(key),
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode != 0:
            msg = f"cannot sign that ssh key: {err.decode().strip()}"
            raise ValueError(msg)
        return (Path(tmp) / "key-cert.pub").read_text().strip()
