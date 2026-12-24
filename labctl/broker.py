"""labd: the lease broker, a JSON-lines server on a Unix socket.

Each request is one JSON object per line with an `op` field; each reply is one line with
`ok` plus either result fields or `error`. Ops:

- `acquire {owner, ref, names}` and `hold {owner, ref, names, ttl}` queue a request and reply
  `{id, position}`; position 0 means granted, n >= 1 is the place in the queue. A granted lease
  whose devices still boot after their power came on also gets `booting_s`, the seconds until
  they are ready. Both take optional `parent` (the session lease a run leases from) and `slot`
  (false for a session lease, which takes no capacity slot).
- `wait {id, timeout}` long-polls: it renews the request and replies the same way after the
  next state change, once its devices booted, or after `timeout` seconds. Clients loop on it
  while queued or booting, so a broker restart only drops one poll and the queue survives.
- `heartbeat {id}` renews a lease, `release {id}` drops it, `status` lists leases and queue.
- `keep {id, ttl}` turns a lease into a hold of `ttl` seconds in place, so a run kept up
  after `lab run` returns keeps its slot and account without a queue round trip.
- `reload` rereads the config: the leasable names (account sets, devices and `[bench]`), the
  devices' power sockets with `[power]`, and the pinned stock firmware; a blocked device that lost
  its pin goes free once no restore of it runs.
- `power_cycle {id, device}` switches the power of a device that lease `id` holds off and on
  again, and replies `{booting_s}` once it is back on. Optional `sockets` cuts only those of the
  device's sockets. A socket it cuts that also feeds a device another lease holds, or a blocked
  device, is refused; a session and its runs share their devices, so a run minds only its sibling
  runs. A device without power sockets that has USB gets its chip reset instead, and replies
  `{booting_s: 0}`.
- `flash {id, device, image}` flashes `image`, a base64 ESP32 app image, onto a device that lease
  `id` holds and that has pinned stock firmware, over OTA, or over USB when that fails, and replies
  `{before, after}`, the builds it ran and runs; `before` is null when the device did not answer.
  Optional `force` takes an image for another chip, flash size or project than the stock one.
- `restore {device}` tries again to bring a blocked device back to its stock firmware, and replies
  once it runs that.

A device with pinned stock firmware is blocked once its last lease ends, and `status` lists it under
`blocked` with why: labd asks it for its build and flashes the stock image when it runs another one.
It stays blocked when that keeps failing, until `restore` succeeds.

State is written to `state_file` (temp file + rename) after every change and reloaded
on start, where the blocked devices get checked again.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

from labctl import usb
from labctl.config import BrokerConfig, PowerConfig, load_config
from labctl.devices import Device
from labctl.firmware import MAX_IMAGE_BYTES, Build, Firmware, Pin, load_pins
from labctl.leases import Lease, LeaseManager, device_resource, resource_names
from labctl.power import Power

SWEEP_INTERVAL_S = 1.0
# a flash request carries its image, base64 in its one line, next to a few short fields
LINE_LIMIT = (MAX_IMAGE_BYTES + 2) // 3 * 4 + 4096
LOGGER = logging.getLogger(__name__)


class Broker:
    """Serve the lease protocol on a Unix socket and persist state."""

    def __init__(
        self,
        config: BrokerConfig,
        names: Callable[[], Iterable[str]],
        clock: Callable[[], float] = time.time,
        power: Callable[[], tuple[PowerConfig, Mapping[str, Device]]] | None = None,
        firmware: Firmware | None = None,
    ) -> None:
        """Prepare a broker; `names` returns the leasable names, at start and on `reload`.

        `power` returns the power settings and the devices with their sockets, at those times
        too; without it, labd switches no power. `firmware` flashes the devices with pinned stock
        firmware and brings them back to it, rereading its pins at those times; without it, labd
        flashes nothing.
        """
        self._config = config
        self._names = names
        self._wiring = power
        self._manager = LeaseManager(config.capacity, names(), config.lease_ttl_s, clock)
        self._power = Power(clock)
        if power is not None:
            self._power.configure(*power())
        self._firmware = firmware
        self._reload_firmware()
        # the firmware check of each blocked device; one that failed stays until `restore`
        self._restores: dict[str, asyncio.Task[str | None]] = {}
        self._changed = asyncio.Event()
        self._server: asyncio.Server | None = None
        self._sweeper: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Reload persisted state and start listening."""
        if self._config.state_file.exists():
            self._manager.load(json.loads(self._config.state_file.read_text()))
        self._server = await asyncio.start_unix_server(
            self._handle, path=self._config.socket, limit=LINE_LIMIT
        )
        self._sweeper = asyncio.create_task(self._sweep_loop())
        self._check_blocked()

    async def stop(self) -> None:
        """Stop listening, sweeping and checking firmware, and let running power commands finish.

        A device whose check stops stays blocked, and the next start checks it again.
        """
        assert self._server is not None and self._sweeper is not None
        self._sweeper.cancel()
        for task in self._restores.values():
            task.cancel()
        await asyncio.gather(*self._restores.values(), return_exceptions=True)
        self._server.close()
        await self._server.wait_closed()
        await self._power.drain()

    async def serve_forever(self) -> None:
        """Start and run until cancelled."""
        await self.start()
        assert self._server is not None
        await self._server.serve_forever()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer every request line on one connection."""
        with contextlib.closing(writer):
            while line := await reader.readline():
                try:
                    reply = {"ok": True, **await self._dispatch(json.loads(line))}
                except (KeyError, ValueError) as err:
                    reply = {"ok": False, "error": str(err.args[0] if err.args else err)}
                writer.write(json.dumps(reply).encode() + b"\n")
                await writer.drain()

    async def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        """Run one request against the lease manager."""
        op = req["op"]
        if op == "status":
            return {"capacity": self._manager.capacity, **self._manager.to_dict()}
        if op == "wait":
            return await self._wait(req["id"], float(req["timeout"]))
        if op == "heartbeat":
            expires = self._manager.heartbeat(req["id"]).expires
            self._save()
            return {"expires": expires}
        if op == "keep":
            expires = self._manager.keep(req["id"], float(req["ttl"])).expires
            self._save()
            return {"expires": expires}
        if op == "reload":
            self._manager.names = frozenset(self._names())
            if self._wiring is not None:
                self._power.configure(*self._wiring())
            self._reload_firmware()
            self._unblock_unchecked()
            return {"names": sorted(self._manager.names)}
        if op == "power_cycle":
            return await self._power_cycle(req["id"], req["device"], req.get("sockets", ()))
        if op == "flash":
            return await self._flash(
                req["id"], req["device"], req["image"], bool(req.get("force", False))
            )
        if op == "restore":
            return await self._restore_again(req["device"])
        if op == "release":
            self._manager.release(req["id"])
            self._check_blocked()
            self._update_power()
            result: dict[str, Any] = {}
        elif op in ("acquire", "hold"):
            lease = self._manager.request(
                owner=req["owner"],
                ref=req["ref"],
                names=req.get("names", ()),
                ttl=float(req["ttl"]) if op == "hold" else None,
                parent=req.get("parent"),
                slot=bool(req.get("slot", True)),
            )
            self._update_power()
            result = self._position(lease.id)
        else:
            msg = f"unknown op {op}"
            raise ValueError(msg)
        self._save()
        self._notify()
        return result

    async def _wait(self, lease_id: str, timeout: float) -> dict[str, Any]:
        """Renew a request and reply once its position may have changed or its devices booted."""
        self._manager.heartbeat(lease_id)
        self._save()
        if self._manager.position(lease_id) > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), timeout)
        elif booting := self._position(lease_id).get("booting_s"):
            await asyncio.sleep(min(booting, timeout))
        return self._position(lease_id)

    async def _power_cycle(
        self, lease_id: str, device: str, sockets: Iterable[str]
    ) -> dict[str, Any]:
        """Switch a device the lease holds, or `sockets` of it, off and on; reply its boot time.

        A device without power sockets gets its chip reset over USB instead.
        """
        name = device_resource(device)
        holder = self._holder(lease_id, name)
        if not sockets and not self._power.has_sockets(name):
            return await self._reset(name)
        # names held by leases other than this one, its runs and its session, whose devices a
        # socket may share
        others = {
            held
            for lease in self._manager.leases
            if lease.id not in (lease_id, holder.parent) and lease.parent != lease_id
            for held in lease.names
        }
        # a blocked device may be taking its stock firmware
        others |= set(self._manager.blocked)
        if shared := sorted(self._power.sharing(name, sockets) & others):
            msg = (
                f"{name} shares a power socket with {', '.join(shared)},"
                " held by another lease or blocked"
            )
            raise ValueError(msg)
        if failed := await self._power.cycle(name, sockets):
            raise ValueError("; ".join(failed))
        return {"booting_s": self._power.booting([name])}

    async def _reset(self, name: str) -> dict[str, Any]:
        """Reset the chip of a device over USB; reply no boot time, as it has no power socket."""
        try:
            await usb.reset(name.removeprefix("device:"))
        except usb.NoUsbError:
            msg = f"{name} is not on a power socket and has no USB to reset it over"
            raise ValueError(msg) from None
        except usb.UsbError as err:
            msg = f"resetting {name} over USB failed: {err}"
            raise ValueError(msg) from err
        return {"booting_s": 0.0}

    async def _flash(self, lease_id: str, device: str, image: str, force: bool) -> dict[str, Any]:
        """Flash a base64 image onto a device the lease holds; reply its builds before and after."""
        self._holder(lease_id, device_resource(device))
        if self._firmware is None:
            msg = "this labd flashes no firmware"
            raise ValueError(msg)
        before, after = await self._firmware.flash(device, base64.b64decode(image), force)
        return {"before": None if before is None else str(before), "after": str(after)}

    async def _restore_again(self, device: str) -> dict[str, Any]:
        """Check a blocked device's firmware again; reply once it runs its stock firmware."""
        name = device_resource(device)
        if name not in self._manager.blocked:
            msg = f"{name} is not blocked"
            raise ValueError(msg)
        task = self._restores.get(name)
        if task is None or task.done():
            task = self._restores[name] = asyncio.create_task(self._restore(name))
        if failure := await asyncio.shield(task):
            raise ValueError(failure)
        return {}

    def _check_blocked(self) -> None:
        """Start a firmware check of each blocked device without one, running or failed."""
        for name in self._manager.blocked:
            if name not in self._restores:
                self._restores[name] = asyncio.create_task(self._restore(name))

    async def _restore(self, name: str) -> str | None:
        """Bring a blocked device back to its stock firmware and unblock it.

        Returns why it stays blocked, or None.
        """
        device = name.removeprefix("device:")
        report = partial(self._manager.block, name)
        try:
            failure = await self._firmware.restore(device, report) if self._firmware else None
        except Exception as err:
            LOGGER.exception("checking the firmware of %s failed", name)
            failure = f"{type(err).__name__}: {err}"
        if failure is None:
            self._restores.pop(name, None)
            self._manager.unblock(name)
        else:
            self._manager.block(
                name,
                f"its stock firmware did not come back: {failure};"
                f" `lab hw restore {device}` tries again",
            )
        self._save()
        self._notify()
        self._update_power()
        return failure

    def _unblock_unchecked(self) -> None:
        """Unblock each blocked device that lost its pin, unless its restore still runs."""
        unblocked = False
        for name in self._manager.blocked:
            task = self._restores.get(name)
            if name in self._manager.checked or (task is not None and not task.done()):
                continue
            self._restores.pop(name, None)
            self._manager.unblock(name)
            unblocked = True
        if unblocked:
            self._save()
            self._notify()
            self._update_power()

    def _holder(self, lease_id: str, name: str) -> Lease:
        """Return the granted lease `lease_id`; raises ValueError when it does not hold `name`."""
        holder = next((lease for lease in self._manager.leases if lease.id == lease_id), None)
        if holder is None or name not in holder.names:
            msg = f"lease {lease_id} does not hold {name}"
            raise ValueError(msg)
        return holder

    async def _sweep_loop(self) -> None:
        """Expire leases and waiters that stopped heartbeating, and switch power to match."""
        while True:
            await asyncio.sleep(SWEEP_INTERVAL_S)
            if self._manager.sweep():
                self._check_blocked()
                self._save()
                self._notify()
            self._update_power()

    def _position(self, lease_id: str) -> dict[str, Any]:
        """Return a request's position, with `booting_s` while a granted one's devices boot."""
        reply: dict[str, Any] = {"id": lease_id, "position": self._manager.position(lease_id)}
        granted = [lease for lease in self._manager.leases if lease.id == lease_id]
        if granted and (booting := self._power.booting(granted[0].names)) > 0:
            reply["booting_s"] = booting
        return reply

    def _update_power(self) -> None:
        """Switch the power sockets to what the granted leases and the blocked devices need."""
        held = [name for lease in self._manager.leases for name in lease.names]
        self._power.update([*held, *self._manager.blocked])

    def _reload_firmware(self) -> None:
        """Reread the pinned stock firmware; its devices are the ones checked after their lease."""
        if self._firmware is not None:
            self._firmware.reload()
            self._manager.checked = frozenset(map(device_resource, self._firmware.pinned))

    def _save(self) -> None:
        """Persist state atomically."""
        tmp = self._config.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._manager.to_dict(), indent=2))
        os.replace(tmp, self._config.state_file)

    def _notify(self) -> None:
        """Wake long-polling waiters so they report their new position."""
        self._changed.set()
        self._changed = asyncio.Event()


def main() -> None:
    """Run labd with the lab config."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # its connection logs would drown the firmware checks' own
    logging.getLogger("aioesphomeapi").setLevel(logging.ERROR)
    config = load_config()
    firmware = Firmware(_firmware_wiring, partial(_build, config.root / "secrets"))
    broker = Broker(config.broker, lease_names, power=_power_wiring, firmware=firmware)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(broker.serve_forever())


def lease_names() -> frozenset[str]:
    """Return the leasable names of the lab config as it is on disk now."""
    config = load_config()
    # a home theater set leases its members
    devices = [device_id for device_id, device in config.devices.items() if not device.members]
    return resource_names(config.accounts, devices, config.bench)


def _power_wiring() -> tuple[PowerConfig, dict[str, Device]]:
    """Return the power settings and the devices of the lab config as it is on disk now."""
    config = load_config()
    return config.power, config.devices


def _firmware_wiring() -> tuple[dict[str, Pin], dict[str, str]]:
    """Return the pinned stock firmware, and the ESPHome host of each device in the lab config."""
    devices = load_config().devices
    return load_pins(), {device_id: d.esphome for device_id, d in devices.items() if d.esphome}


async def _build(secrets_dir: Path, host: str) -> Build | None:
    """Return the build the device at `host` reports, as `esphome.build` does."""
    # aioesphomeapi is an optional extra, needed only once a device has pinned stock firmware
    from labctl import esphome

    return await esphome.build(secrets_dir, host)
