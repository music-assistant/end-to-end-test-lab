"""Power sockets of bench devices: on while a lease needs them, off once they are idle.

labd cannot read a socket's state. It runs the bench owner's `COMMAND on|off <socket>`, remembers
what it switched, and sends a command that failed again while it is still wanted. After a restart
it knows no socket to be on, so the sockets of granted leases go on again, and it counts every
socket as just used, so one that stays unused goes off after `idle_off_min`. A power cycle checks
its off at the devices: a device answers its `probe` address through its first socket, so those
whose first socket it cuts must stop answering it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import signal
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path

from labctl.config import PowerConfig
from labctl.devices import Device, answers, wait_answer
from labctl.leases import device_resource

# on labd's own host: the lab config is on the volume every session can write
COMMAND = Path("/etc/lab/power")
COMMAND_TIMEOUT_S = 30.0
# how long a power cycle keeps a device off
CYCLE_PAUSE_S = 5.0
# how long a power cycle waits for the devices on its sockets to stop answering their probe
OFF_TIMEOUT_S = 20.0
# how long after a failed command a socket gets it again, while it is still wanted
RETRY_S = 60.0
LOGGER = logging.getLogger(__name__)


class Power:
    """Switch the sockets of leased devices on, and off once no lease needed them for a while."""

    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        probe: Callable[[str], Awaitable[bool]] = answers,
    ) -> None:
        """Start without sockets; `configure` sets them. `probe` tries a probe address once."""
        self._clock = clock
        self._probe = probe
        self._config = PowerConfig()
        # socket ids by device lease name
        self._sockets: dict[str, tuple[str, ...]] = {}
        # probe addresses by device lease name
        self._addresses: dict[str, str] = {}
        # sockets labd switched on, with the time they went on
        self._on: dict[str, float] = {}
        self._off: set[str] = set()
        # sockets with an on still to finish; their devices boot from when it does
        self._switching: set[str] = set()
        # sockets whose last command failed, with when they get it again
        self._retry: dict[str, float] = {}
        # when a granted lease last needed each socket
        self._used: dict[str, float] = {}
        # one command per socket at a time, in the order they were asked for
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._tasks: set[asyncio.Task[str | None]] = set()

    def configure(self, config: PowerConfig, devices: Mapping[str, Device]) -> None:
        """Set the power settings and the devices; a new socket counts as just used."""
        self._config = config
        self._sockets = {
            device_resource(device_id): device.power
            for device_id, device in devices.items()
            if device.power
        }
        self._addresses = {
            device_resource(device_id): device.probe
            for device_id, device in devices.items()
            if device.probe
        }
        now = self._clock()
        sockets = {socket for held in self._sockets.values() for socket in held}
        self._used = {socket: self._used.get(socket, now) for socket in sockets}
        self._on = {socket: on for socket, on in self._on.items() if socket in sockets}
        self._off &= sockets

    def update(self, names: Iterable[str]) -> None:
        """Switch the sockets for the names the granted leases hold now.

        A socket they need goes on when it is not known to be on, and one that no lease needed for
        `idle_off_min` goes off. A command that failed is sent again `RETRY_S` later while it is
        still wanted. The commands run in the background.
        """
        now = self._clock()
        needed = self._sockets_of(names)
        for socket in needed:
            self._used[socket] = now
            if socket not in self._switching and (
                socket not in self._on or now >= self._retry.get(socket, math.inf)
            ):
                # a retry keeps the first try's time, so failing ones do not keep a lease waiting
                self._on.setdefault(socket, now)
                self._off.discard(socket)
                self._switching.add(socket)
                self._spawn("on", socket)
        idle_s = self._config.idle_off_min * 60
        for socket, used in self._used.items():
            if (
                socket not in needed
                and socket not in self._off
                and now - used >= idle_s
                and now >= self._retry.get(socket, now)
            ):
                self._on.pop(socket, None)
                self._off.add(socket)
                self._spawn("off", socket)

    def booting(self, names: Iterable[str]) -> float:
        """Return how many seconds the devices of these lease names still need to boot."""
        now = self._clock()
        starts = [
            now if socket in self._switching else self._on.get(socket, now)
            for socket in self._sockets_of(names)
        ]
        return max([0.0, *(start + self._config.boot_s - now for start in starts)])

    def has_sockets(self, name: str) -> bool:
        """Return whether the device of a lease name is on a power socket."""
        return name in self._sockets

    def sharing(self, name: str, sockets: Iterable[str] = ()) -> set[str]:
        """Return the other device lease names on the device's power sockets, or on `sockets`.

        Raises ValueError for a device without power sockets, or for a socket it is not on.
        """
        cut = set(self._cut(name, sockets))
        return {
            other
            for other, held in self._sockets.items()
            if other != name and cut.intersection(held)
        }

    async def cycle(self, name: str, sockets: Iterable[str] = ()) -> list[str]:
        """Switch a device's power sockets, or `sockets` of them, off and after a pause on again.

        Returns the failures. The devices whose first socket the cycle cuts must stop answering
        their probe within `OFF_TIMEOUT_S`, and the pause starts once they did; one that still
        answers is a failure. Raises ValueError as `sharing` does.
        """
        sockets = self._cut(name, sockets)
        for socket in sockets:
            # on from now: nothing else switches it during the cycle, and its devices boot anew
            self._on[socket] = self._clock()
            self._off.discard(socket)
            self._switching.add(socket)
        failed = await asyncio.gather(*(self._switch("off", socket) for socket in sockets))
        try:
            if not any(failed):
                failed.append(await self._confirm_off(name, sockets))
            await asyncio.sleep(CYCLE_PAUSE_S)
        finally:
            # whatever stopped the wait, the sockets go on again
            failed += await asyncio.gather(*(self._switch("on", socket) for socket in sockets))
        return [failure for failure in failed if failure is not None]

    async def drain(self) -> None:
        """Wait for the commands running in the background."""
        await asyncio.gather(*self._tasks)

    def _cut(self, name: str, sockets: Iterable[str]) -> tuple[str, ...]:
        """Return the sockets of a device that a cycle cuts: `sockets`, or else all of them."""
        held = self._sockets.get(name)
        if not held:
            msg = f"{name} is not on a power socket"
            raise ValueError(msg)
        cut = tuple(sockets) or held
        if foreign := [socket for socket in cut if socket not in held]:
            msg = f"{name} is not on socket {', '.join(foreign)}"
            raise ValueError(msg)
        return cut

    def _sockets_of(self, names: Iterable[str]) -> set[str]:
        """Return the sockets the devices among these lease names need."""
        return {socket for name in names for socket in self._sockets.get(name, ())}

    def _spawn(self, action: str, socket: str) -> None:
        """Switch a socket in the background."""
        task = asyncio.create_task(self._switch(action, socket))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _switch(self, action: str, socket: str) -> str | None:
        """Run the command for one socket; return the failure, also logged, or None."""
        async with self._locks[socket]:
            failure = await _run([str(COMMAND), action, socket])
            if failure is None:
                self._retry.pop(socket, None)
            else:
                self._retry[socket] = self._clock() + RETRY_S
            if action == "on":
                self._switching.discard(socket)
                if failure is None and socket in self._on:
                    self._on[socket] = self._clock()
            elif failure is not None:
                # not known to be off, so a later sweep sends the off again
                self._off.discard(socket)
        if failure is None:
            LOGGER.info("switched socket %s %s", socket, action)
            return None
        failure = f"switching socket {socket} {action} failed: {failure}"
        LOGGER.warning("%s", failure)
        return failure

    async def _confirm_off(self, name: str, sockets: tuple[str, ...]) -> str | None:
        """Wait until the devices whose first socket is in `sockets` stop answering their probe.

        Returns the failure, or None.
        """
        probed = [
            (other, self._addresses[other])
            for other in (name, *sorted(self.sharing(name, sockets)))
            if other in self._addresses and self._sockets[other][0] in sockets
        ]
        dark = await asyncio.gather(
            *(
                wait_answer(address, answering=False, timeout_s=OFF_TIMEOUT_S, probe=self._probe)
                for _, address in probed
            )
        )
        if all(dark):
            return None
        other, address = probed[dark.index(False)]
        failure = (
            f"socket {' or '.join(sockets)} did not switch off: {other} still answers on"
            f" {address} {OFF_TIMEOUT_S:g} s later"
        )
        LOGGER.warning("%s", failure)
        return failure


async def _run(argv: list[str]) -> str | None:
    """Run a command; return why it failed, or None. It is killed after the timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as err:
        return str(err)
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), COMMAND_TIMEOUT_S)
    except TimeoutError:
        # its whole group: a child that holds stderr open would keep the wait going
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return f"timed out after {COMMAND_TIMEOUT_S:g} s"
    if proc.returncode != 0:
        return stderr.decode(errors="replace").strip() or f"exit code {proc.returncode}"
    return None
