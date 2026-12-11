"""lab-scheduler: book sessions on this bench over a WebSocket, which keeps them alive.

A maintainer's agent opens a WebSocket at `/session`. Every message is a JSON object with a
`type`. From the client:

- `book {names, minutes, purpose, owner, ssh_key}` books a session on these resource names (see
  `hello`) for `minutes`: 60 by default, at most 240 with bench hardware and a week without.
  `owner` counts only on a connection that did not come through Cloudflare Access. `ssh_key` is
  the public key the session's certificate is for. A microphone or line input brings `audio`, the
  whole audio interface: only one session at a time can capture from it.
- `resume {session}` reattaches to a session whose connection dropped less than `grace_s` ago.
- `extend {minutes}` pushes the end back, while no request waits for the session's resources.
- `end` ends the session.

From the scheduler:

- `hello {names}` on connect: every resource name the bench leases.
- `queued {position}` while the request waits, `booting {in_s}` once it is granted while its
  devices still boot after their power came on, then `ready {session, ends, host, host_key, user,
  jump_user, cert, haos}`: ssh to `user@host`, which has `host_key`, through `jump_user` on
  lab-control, with `cert`. `haos` lists the session's HAOS VMs as `{slot, address, url}`.
- `extended {ends, cert}`, `ending {in_s}` before the end, `ended {reason}` and `error {error}`.

A request that came through Cloudflare without an Access user is refused.

The session is a session lease in labd, which the scheduler heartbeats while the session lasts,
a container on the host that only the session's certificate opens, and a HAOS VM for each
`haos:<n>` it holds. It ends on `end`, at its end time, or when its connection stays gone for
`grace_s`; its container and HAOS VMs go with it, and its lease once they are gone.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
from aiohttp import WSMsgType, web

from labctl.broker import lease_names
from labctl.broker_client import BrokerClient, BrokerError
from labctl.config import load_config
from labctl.leases import AUDIO, has_hardware
from labctl.sessions import SessionHost, SessionHostError, sign_key

DEFAULT_MINUTES = 60.0
MAX_HARDWARE_MINUTES = 240.0
MAX_MINUTES = 7 * 24 * 60.0
# resource kinds on the bench's audio interface
AUDIO_KINDS = ("mic", "line")
# header Cloudflare Access sets to the logged in user's email
ACCESS_USER_HEADER = "Cf-Access-Authenticated-User-Email"
# header on every request that came through Cloudflare, Access or not
CLOUDFLARE_HEADER = "Cf-Connecting-Ip"
TICK_S = 1.0
# session containers the host's lab-session helper numbers 1 to this
MAX_SESSIONS = 16
LOGGER = logging.getLogger(__name__)


@dataclass
class Session:
    """A granted session: its labd lease and the connection that keeps it alive."""

    id: str
    owner: str
    names: tuple[str, ...]
    ends: float
    ws: web.WebSocketResponse | None
    beat: float
    detached: float | None = None
    warned: bool = False
    ssh_key: str | None = None
    # its container on the host: number, address and ssh host key
    number: int | None = None
    address: str | None = None
    host_key: str | None = None
    # its HAOS VMs: the address of each slot
    haos: dict[int, str] = field(default_factory=dict)


class Scheduler:
    """Serve session bookings on a WebSocket and keep the granted sessions' leases alive."""

    def __init__(
        self,
        broker: BrokerClient,
        names: Callable[[], Iterable[str]],
        heartbeat_s: float,
        grace_s: float = 60,
        warn_s: float = 300,
        clock: Callable[[], float] = time.time,
        host: SessionHost | None = None,
        ca: Path | None = None,
    ) -> None:
        """Prepare a scheduler; `names` returns the bench's resource names.

        `heartbeat_s` paces lease heartbeats and queue polls. A session warns `warn_s` before its
        end and survives a dropped connection for `grace_s`. With `host`, each session gets its own
        container, with the bench hardware it holds, and its HAOS VMs; with `ca`, a certificate for
        the ssh key it books with.
        """
        self._broker = broker
        self._names = names
        self._heartbeat_s = heartbeat_s
        self._grace_s = grace_s
        self._warn_s = warn_s
        self._clock = clock
        self._host = host
        self._ca = ca
        self._sessions: dict[str, Session] = {}
        # container numbers in use, until their container is destroyed
        self._numbers: set[int] = set()
        # ended sessions whose container or HAOS VMs are not destroyed yet; they keep their lease
        # until those are
        self._undestroyed: dict[str, Session] = {}
        # the host makes one container and one HAOS VM at a time
        self._creating = asyncio.Lock()
        self._cloning = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._keeper: asyncio.Task[None] | None = None

    @property
    def sessions(self) -> list[Session]:
        """Sessions that are granted and not ended."""
        return list(self._sessions.values())

    def app(self) -> web.Application:
        """Return the web app, with the keeper that heartbeats and ends sessions."""
        app = web.Application()
        app.router.add_get("/session", self._handle)
        app.on_startup.append(self._start_keeper)
        app.on_shutdown.append(self._stop)
        return app

    async def _handle(self, request: web.Request) -> web.WebSocketResponse:
        """Run one connection: book or resume a session, then serve it until it ends or drops."""
        ws = web.WebSocketResponse(heartbeat=self._heartbeat_s)
        await ws.prepare(request)
        inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        reader = asyncio.create_task(_read(ws, inbox))
        access_user = request.headers.get(ACCESS_USER_HEADER)
        try:
            await ws.send_json({"type": "hello", "names": sorted(self._names())})
            if access_user is None and CLOUDFLARE_HEADER in request.headers:
                # through the tunnel, but nobody checked who this is
                error = "this bench's tunnel is not behind Cloudflare Access"
                await ws.send_json({"type": "error", "error": error})
            elif (session := await self._open(ws, inbox, access_user)) is not None:
                await self._serve(ws, inbox, session)
        except (BrokerError, OSError, ValueError, asyncio.IncompleteReadError) as err:
            await _send(ws, {"type": "error", "error": str(err)})
        finally:
            reader.cancel()
            # aiohttp cancels the handler when the connection drops; a session on this
            # connection then waits for a resume until the keeper ends it
            for session in self.sessions:
                if session.ws is ws:
                    session.ws = None
                    session.detached = self._clock()
            await ws.close()
        return ws

    async def _open(
        self,
        ws: web.WebSocketResponse,
        inbox: asyncio.Queue[dict[str, Any] | None],
        access_user: str | None,
    ) -> Session | None:
        """Book or resume a session from the first message; None when that fails."""
        first = await inbox.get()
        if first is None:
            return None
        owner = access_user or str(first.get("owner") or "local")
        if first.get("type") == "resume":
            return await self._resume(ws, owner, str(first.get("session")))
        if first.get("type") == "book":
            return await self._book(ws, inbox, owner, first)
        await _send(ws, {"type": "error", "error": "send book or resume first"})
        return None

    async def _book(
        self,
        ws: web.WebSocketResponse,
        inbox: asyncio.Queue[dict[str, Any] | None],
        owner: str,
        req: dict[str, Any],
    ) -> Session | None:
        """Lease the session's names, report the wait until they are ready, and start it."""
        names = _with_audio(str(name) for name in req.get("names", ()))
        minutes = _minutes(req.get("minutes", DEFAULT_MINUTES))
        if minutes is None or (has_hardware(names) and minutes > MAX_HARDWARE_MINUTES):
            limit = f"at most {MAX_HARDWARE_MINUTES:.0f} with bench hardware"
            await _send(ws, {"type": "error", "error": f"minutes must be above 0 and {limit}"})
            return None
        purpose = str(req.get("purpose") or "session")
        try:
            reply = await self._broker.call(
                "acquire", owner=owner, ref=purpose, names=list(names), slot=False
            )
        except BrokerError as err:
            await _send(ws, {"type": "error", "error": str(err)})
            return None
        lease_id: str = reply["id"]
        try:
            position = None
            while reply["position"] > 0 or "booting_s" in reply:
                if reply["position"] != position:
                    position = reply["position"]
                    await ws.send_json(_waiting(reply))
                poll = asyncio.create_task(
                    self._broker.call("wait", id=lease_id, timeout=self._heartbeat_s)
                )
                message = asyncio.create_task(inbox.get())
                done, _ = await asyncio.wait({poll, message}, return_when=asyncio.FIRST_COMPLETED)
                if message in done:
                    # gone or cancelled while waiting: free its place
                    poll.cancel()
                    await self._broker.release(lease_id)
                    return None
                message.cancel()
                reply = poll.result()
        except BaseException:
            with contextlib.suppress(BrokerError, OSError):
                await self._broker.release(lease_id)
            raise
        now = self._clock()
        ssh_key = str(req["ssh_key"]) if req.get("ssh_key") else None
        session = Session(lease_id, owner, names, now + minutes * 60, ws, now, ssh_key=ssh_key)
        self._sessions[session.id] = session
        try:
            cert = await self._certificate(session)
            if self._host is not None:
                # its own task, so a dropped connection does not stop the host halfway
                await asyncio.shield(self._spawn(self._start(session)))
        except (SessionHostError, ValueError) as err:
            await self._end(session, f"it could not start: {err}")
            return None
        LOGGER.info("session %s of %s: %s", session.id, owner, ", ".join(names) or "-")
        await ws.send_json(_ready(session, cert))
        return session

    async def _resume(
        self, ws: web.WebSocketResponse, owner: str, session_id: str
    ) -> Session | None:
        """Reattach a connection to the owner's session within its grace period."""
        session = self._sessions.get(session_id)
        if session is None or session.owner != owner:
            await _send(ws, {"type": "error", "error": f"no session {session_id} of {owner}"})
            return None
        if session.ws is not None:
            await session.ws.close()
        session.ws = ws
        session.detached = None
        await ws.send_json(_ready(session, await self._certificate(session)))
        return session

    async def _serve(
        self,
        ws: web.WebSocketResponse,
        inbox: asyncio.Queue[dict[str, Any] | None],
        session: Session,
    ) -> None:
        """Answer the client's messages until the session ends or its connection drops."""
        while session.id in self._sessions and session.ws is ws:
            message = await inbox.get()
            if message is None:
                return
            if message.get("type") == "end":
                # its own task, so the container goes even when the client leaves right away
                await asyncio.shield(self._spawn(self._end(session, "ended by its holder")))
            elif message.get("type") == "extend":
                await self._extend(ws, session, _minutes(message.get("minutes")))
            else:
                error = f"unknown type {message.get('type')}"
                await ws.send_json({"type": "error", "error": error})

    async def _extend(
        self, ws: web.WebSocketResponse, session: Session, minutes: float | None
    ) -> None:
        """Push the end back unless another request waits for one of the session's resources."""
        try:
            queue = (await self._broker.status())["queue"]
        except (BrokerError, OSError, asyncio.IncompleteReadError) as err:
            await _send(ws, {"type": "error", "error": f"cannot extend: {err}"})
            return
        # the session's own runs wait for a slot, not for its resources
        others = [lease for lease in queue if lease.get("parent") != session.id]
        wanted = {name for lease in others for name in lease["names"]} & set(session.names)
        if minutes is None or wanted:
            reason = f"{', '.join(sorted(wanted))} wanted" if wanted else "minutes must be above 0"
            await _send(ws, {"type": "error", "error": f"cannot extend: {reason}"})
            return
        if session.id not in self._sessions:
            return
        session.ends += minutes * 60
        session.warned = False
        cert = await self._certificate(session)
        await _send(ws, {"type": "extended", "ends": session.ends, "cert": cert})

    async def _keep(self) -> None:
        """Heartbeat every session's lease, warn before its end and end it when it is over.

        Ended sessions whose container or HAOS VMs are still there get their destroy retried.
        """
        while True:
            await asyncio.sleep(TICK_S)
            for session in self.sessions:
                try:
                    await self._tick(session)
                except Exception:
                    LOGGER.exception("keeping session %s", session.id)
            for session in list(self._undestroyed.values()):
                try:
                    await self._retry_destroy(session)
                except Exception:
                    LOGGER.exception("destroying what session %s had on the host", session.id)

    async def _tick(self, session: Session) -> None:
        """Do what one session needs now."""
        now = self._clock()
        if now >= session.ends:
            await self._end(session, "its time is up")
        elif session.detached is not None and now - session.detached >= self._grace_s:
            await self._end(session, "its connection was gone too long")
        else:
            if not session.warned and session.ends - now <= self._warn_s:
                session.warned = True
                await _send(session.ws, {"type": "ending", "in_s": round(session.ends - now)})
            if now - session.beat >= self._heartbeat_s:
                try:
                    await self._broker.call("heartbeat", id=session.id)
                    session.beat = now
                except BrokerError:
                    await self._end(session, "labd dropped its lease")
                except (OSError, asyncio.IncompleteReadError):
                    # labd unreachable: try again next tick, within the lease's ttl
                    pass

    async def _end(self, session: Session, reason: str) -> None:
        """Destroy the session's container and HAOS VMs, release its lease and tell its connection.

        When they cannot all be destroyed, the session keeps its lease until a retry destroys them.
        Ending twice is harmless.
        """
        if self._sessions.pop(session.id, None) is None:
            return
        LOGGER.info("session %s of %s ended: %s", session.id, session.owner, reason)
        if self._host is None or await self._destroy_all(session):
            with contextlib.suppress(BrokerError, OSError):
                await self._broker.release(session.id)
        else:
            # the container may still hold the session's hardware, a HAOS VM its slot
            LOGGER.warning("session %s keeps its lease until its container and HAOS go", session.id)
            self._undestroyed[session.id] = session
        ws, session.ws = session.ws, None
        await _send(ws, {"type": "ended", "reason": reason})
        if ws is not None:
            await ws.close()

    async def _certificate(self, session: Session) -> str | None:
        """Return a certificate that opens the session's container until its end, if it can."""
        if self._ca is None or session.ssh_key is None:
            return None
        principals = ["jump", f"session-{session.id}"]
        identity = f"{session.owner} {session.id}"
        return await sign_key(self._ca, session.ssh_key, identity, principals, session.ends)

    async def _start(self, session: Session) -> None:
        """Give the session its HAOS VMs, then its container, which gets their addresses."""
        await self._create_haos(session)
        await self._create_container(session)

    async def _create_haos(self, session: Session) -> None:
        """Clone the session's HAOS VMs; one made for a session that ended meanwhile goes."""
        assert self._host is not None
        for slot in _haos_slots(session.names):
            # under the lock: the next session with this slot clones it only once a leftover is gone
            async with self._cloning:
                try:
                    address = await self._host.create_haos(slot, session.id)
                except BaseException:
                    await self._destroy_haos(slot)
                    raise
                if session.id not in self._sessions:
                    await self._destroy_haos(slot)
                    msg = "the session ended while its HAOS was made"
                    raise SessionHostError(msg)
            session.haos[slot] = address

    async def _create_container(self, session: Session) -> None:
        """Give the session its container; one made for a session that ended meanwhile goes."""
        assert self._host is not None
        names = _host_names(session.names)
        number = self._take_number()
        async with self._creating:
            try:
                address, host_key = await self._host.create(number, session.id, names)
            except BaseException:
                await self._destroy(number)
                raise
        if session.id not in self._sessions:
            await self._destroy(number)
            msg = "the session ended while its container was made"
            raise SessionHostError(msg)
        session.number, session.address, session.host_key = number, address, host_key

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run `coro` as a task the scheduler holds on to, whoever waits for it."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._forget)
        return task

    def _forget(self, task: asyncio.Task[Any]) -> None:
        """Drop a finished task; whoever waited for it saw its error, else it is logged here."""
        self._tasks.discard(task)
        if not task.cancelled() and (err := task.exception()) is not None:
            LOGGER.debug("background task failed: %s", err)

    def _take_number(self) -> int:
        """Reserve the lowest free container number."""
        free = sorted(set(range(1, MAX_SESSIONS + 1)) - self._numbers)
        if not free:
            msg = "every session container is in use"
            raise SessionHostError(msg)
        self._numbers.add(free[0])
        return free[0]

    async def _destroy(self, number: int) -> bool:
        """Destroy a session container and free its number; return whether it is gone.

        A failure is only logged.
        """
        assert self._host is not None
        try:
            await self._host.destroy(number)
        except (SessionHostError, OSError) as err:
            LOGGER.warning("%s", err)
            return False
        self._numbers.discard(number)
        return True

    async def _destroy_haos(self, slot: int) -> bool:
        """Destroy a HAOS VM; return whether it is gone. A failure is only logged."""
        assert self._host is not None
        try:
            await self._host.destroy_haos(slot)
        except (SessionHostError, OSError) as err:
            LOGGER.warning("%s", err)
            return False
        return True

    async def _destroy_all(self, session: Session) -> bool:
        """Destroy the session's container and HAOS VMs side by side; return whether all are gone.

        What is gone is forgotten, so a retry destroys only what is left: a freed container number
        may be another session's by then.
        """

        async def container(number: int) -> None:
            if await self._destroy(number):
                session.number = None

        async def haos(slot: int) -> None:
            if await self._destroy_haos(slot):
                del session.haos[slot]

        await asyncio.gather(
            *([container(session.number)] if session.number is not None else []),
            *(haos(slot) for slot in list(session.haos)),
        )
        return session.number is None and not session.haos

    async def _retry_destroy(self, session: Session) -> None:
        """Retry destroying an ended session's container and HAOS VMs at the heartbeat pace.

        Its lease is heartbeated until they are gone, and released then.
        """
        now = self._clock()
        if now - session.beat < self._heartbeat_s:
            return
        session.beat = now
        if await self._destroy_all(session):
            LOGGER.info("session %s: its container and HAOS are gone, lease released", session.id)
            del self._undestroyed[session.id]
            with contextlib.suppress(BrokerError, OSError):
                await self._broker.release(session.id)
        else:
            try:
                await self._broker.call("heartbeat", id=session.id)
            except BrokerError as err:
                LOGGER.warning(
                    "session %s: labd dropped its lease, what it had stays: %s", session.id, err
                )
            except (OSError, asyncio.IncompleteReadError):
                # labd unreachable: try again at the next retry, within the lease's ttl
                pass

    async def _start_keeper(self, _app: web.Application) -> None:
        """Destroy containers and HAOS VMs a previous run left, then start the keeper."""
        if self._host is not None:
            try:
                leftovers, haos = await self._host.existing()
            except (SessionHostError, OSError) as err:
                LOGGER.warning("cannot list leftover session containers and HAOS: %s", err)
                leftovers, haos = [], []
            # their sessions ended with that run; their leases expire on their own
            for number in leftovers:
                self._numbers.add(number)
                await self._destroy(number)
            for slot in haos:
                await self._destroy_haos(slot)
        self._keeper = asyncio.create_task(self._keep())

    async def _stop(self, _app: web.Application) -> None:
        """Stop the keeper and end every session."""
        if self._keeper is not None:
            self._keeper.cancel()
        for session in self.sessions:
            await self._end(session, "the scheduler stopped")


@click.command()
@click.option("--host", default="127.0.0.1", show_default=True, help="Address to listen on.")
@click.option("--port", default=8470, show_default=True, help="Port to listen on.")
@click.option(
    "--helper", required=True, help="Where the host's lab-session helper runs, as root@<host>."
)
@click.option(
    "--helper-key",
    type=click.Path(path_type=Path),
    default=Path("/etc/lab/host_key"),
    show_default=True,
    help="ssh key for the helper; without it, sessions get no container.",
)
@click.option(
    "--ca",
    type=click.Path(path_type=Path),
    default=Path("/etc/lab/ssh_ca"),
    show_default=True,
    help="ssh CA for session certificates; without it, sessions get none.",
)
def main(host: str, port: int, helper: str, helper_key: Path, ca: Path) -> None:
    """Run the session scheduler of this bench."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = load_config()
    broker = BrokerClient(config.broker.socket, config.broker.heartbeat_s)
    session_host = SessionHost(helper, helper_key) if helper_key.exists() else None
    if session_host is None:
        LOGGER.warning("no %s: sessions get no container", helper_key)
    scheduler = Scheduler(
        broker,
        lease_names,
        config.broker.heartbeat_s,
        host=session_host,
        ca=ca if ca.exists() else None,
    )
    web.run_app(scheduler.app(), host=host, port=port, print=None)


async def _read(ws: web.WebSocketResponse, inbox: asyncio.Queue[dict[str, Any] | None]) -> None:
    """Put each JSON message on `inbox`, and None once the connection closes."""
    async for msg in ws:
        if msg.type == WSMsgType.TEXT:
            try:
                await inbox.put(dict(msg.json()))
            except (ValueError, TypeError):
                await _send(ws, {"type": "error", "error": "messages are JSON objects"})
    await inbox.put(None)


async def _send(ws: web.WebSocketResponse | None, message: dict[str, Any]) -> None:
    """Send a message unless the connection is gone."""
    if ws is not None and not ws.closed:
        with contextlib.suppress(ConnectionError):
            await ws.send_json(message)


def _host_names(names: Iterable[str]) -> list[str]:
    """Return the names the host gives a session's container something for.

    That is hardware for the audio interface and devices, and the address of each HAOS VM.
    """
    return [name for name in names if name == AUDIO or name.startswith(("device:", "haos:"))]


def _haos_slots(names: Iterable[str]) -> list[int]:
    """Return the HAOS slots among the names."""
    return sorted(int(name.split(":", 1)[1]) for name in names if name.startswith("haos:"))


def _with_audio(names: Iterable[str]) -> tuple[str, ...]:
    """Return the names, plus the audio interface when they hold any of its inputs."""
    held = tuple(names)
    inputs = any(name.split(":", 1)[0] in AUDIO_KINDS for name in held)
    return (*held, AUDIO) if inputs and AUDIO not in held else held


def _waiting(reply: dict[str, Any]) -> dict[str, Any]:
    """Return the message for a booking labd has not made ready: queued, or booting."""
    if reply["position"] > 0:
        return {"type": "queued", "position": reply["position"]}
    return {"type": "booting", "in_s": round(reply["booting_s"])}


def _ready(session: Session, cert: str | None) -> dict[str, Any]:
    """Return the `ready` message: the session, and how to reach its container."""
    message: dict[str, Any] = {"type": "ready", "session": session.id, "ends": session.ends}
    if session.address is not None:
        message |= {
            "host": session.address,
            "host_key": session.host_key,
            "user": "lab",
            "jump_user": "jump",
            "cert": cert,
        }
    if session.haos:
        message["haos"] = [
            {"slot": slot, "address": address, "url": f"http://{address}"}
            for slot, address in sorted(session.haos.items())
        ]
    return message


def _minutes(value: Any) -> float | None:
    """Return a session length in minutes, or None unless it is above 0 and at most a week."""
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        return None
    return minutes if math.isfinite(minutes) and 0 < minutes <= MAX_MINUTES else None
