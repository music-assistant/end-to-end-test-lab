"""Session containers and HAOS VMs on the bench host, and the ssh certificates that open them.

The host's `lab-session` helper (deploy/v2/lab-session) clones and destroys session containers and
HAOS VMs. The scheduler reaches it over ssh with a key that may run nothing else.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path

# a clone and start take about 15 s on a nested bench; this leaves room for a busy host
CREATE_TIMEOUT_S = 180.0
# the helper waits up to 180 s for a HAOS VM's address
HAOS_TIMEOUT_S = 240.0
# the keeper waits for a destroy, so this plus heartbeat_s must stay below lease_ttl_s
TIMEOUT_S = 60.0


class SessionHostError(Exception):
    """The host's lab-session helper failed."""


class SessionHost:
    """The host's lab-session helper, over ssh."""

    def __init__(self, target: str, key: Path) -> None:
        """Reach the helper as `target` (user@host) with the private `key`."""
        self._target = target
        self._key = key

    async def create(self, number: int, lease: str, names: Iterable[str] = ()) -> tuple[str, str]:
        """Clone and start session container `number` for the lease; return address and host key.

        The container gets the hardware the host maps to these resource names (`audio`,
        `device:<id>`).
        """
        out = await self._run("create", str(number), lease, *names, timeout=CREATE_TIMEOUT_S)
        # its last two lines; pct may print before them
        address, host_key = out.strip().splitlines()[-2:]
        return address, host_key

    async def destroy(self, number: int) -> None:
        """Stop and destroy session container `number`; a missing one is fine."""
        await self._run("destroy", str(number), timeout=TIMEOUT_S)

    async def create_haos(self, slot: int, lease: str) -> str:
        """Clone and start HAOS VM `slot` for the lease; return its address once it has one."""
        out = await self._run("haos", "create", str(slot), lease, timeout=HAOS_TIMEOUT_S)
        # its last line; qm may print before it
        return out.strip().splitlines()[-1]

    async def destroy_haos(self, slot: int) -> None:
        """Stop and destroy HAOS VM `slot`; a missing one is fine."""
        await self._run("haos", "destroy", str(slot), timeout=TIMEOUT_S)

    async def existing(self) -> tuple[list[int], list[int]]:
        """Return the numbers of the session containers and the slots of the HAOS VMs that exist."""
        words = (await self._run("list", timeout=TIMEOUT_S)).split()
        numbers = [int(word) for word in words if word.isdigit()]
        return numbers, [int(word[5:]) for word in words if word.startswith("haos:")]

    async def _run(self, *args: str, timeout: float) -> str:
        """Run the helper with these arguments and return its output; ssh goes after `timeout`."""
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
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            msg = f"lab-session {' '.join(args)} timed out after {timeout:g} s"
            raise SessionHostError(msg) from None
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
