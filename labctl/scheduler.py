"""lab-scheduler: book sessions on this bench over a WebSocket, which keeps them alive.

A maintainer's agent opens a WebSocket at `/session`. Every message is a JSON object with a
`type`. From the client:

- `book {names, minutes, purpose, owner, ssh_key}` books a session on these resource names (see
  `hello`) for `minutes`, 60 by default and at most 240 with bench hardware. `owner` counts only
  on a connection that did not come through Cloudflare Access. `ssh_key` is the public key the
  session's certificate is for.
- `resume {session}` reattaches to a session whose connection dropped less than `grace_s` ago.
- `extend {minutes}` pushes the end back, while no request waits for the session's resources.
- `end` ends the session.

From the scheduler:

- `hello {names}` on connect: every resource name the bench leases.
- `queued {position}` while the request waits, then `ready {session, ends, host, user,
  jump_user, cert}`: ssh to `user@host` through `jump_user` on lab-control, with `cert`.
- `extended {ends, cert}`, `ending {in_s}` before the end, `ended {reason}` and `error {error}`.

The session is a session lease in labd, which the scheduler heartbeats while the session lasts,
and a container on the host that only the session's certificate opens. It ends on `end`, at its
end time, or when its connection stays gone for `grace_s`; its container goes with it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
from aiohttp import WSMsgType, web

from labctl.broker import lease_names
from labctl.broker_client import BrokerClient, BrokerError
from labctl.config import load_config
from labctl.sessions import SessionHost, SessionHostError, sign_key

DEFAULT_MINUTES = 60.0
MAX_HARDWARE_MINUTES = 240.0
# resource kinds that are bench hardware, which caps a session's length
HARDWARE_KINDS = ("device", "mic", "line", "haos")
# header Cloudflare Access sets to the logged in user's email
ACCESS_USER_HEADER = "Cf-Access-Authenticated-User-Email"
TICK_S = 1.0
# session containers the host's lab-session helper numbers 1 to this
MAX_SESSIONS = 20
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
    # its container on the host: number and address
    number: int | None = None
    address: str | None = None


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
        container; with `ca`, a certificate for the ssh key it books with.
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
        try:
            await ws.send_json({"type": "hello", "names": sorted(self._names())})
            session = await self._open(ws, inbox, request.headers.get(ACCESS_USER_HEADER))
            if session is not None:
                await self._serve(ws, inbox, session)
        except (BrokerError, OSError) as err:
            await _send(ws, {"type": "error", "error": str(err)})
        finally:
            reader.cancel()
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
        """Lease the session's names, report the queue position until granted, and start it."""
        names = tuple(str(name) for name in req.get("names", ()))
        minutes = float(req.get("minutes", DEFAULT_MINUTES))
        if minutes <= 0 or (_hardware(names) and minutes > MAX_HARDWARE_MINUTES):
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
            position = 0
            while reply["position"] > 0:
                if reply["position"] != position:
                    position = reply["position"]
                    await ws.send_json({"type": "queued", "position": position})
                poll = asyncio.create_task(
                    self._broker.call("wait", id=lease_id, timeout=self._heartbeat_s)
                )
                message = asyncio.create_task(inbox.get())
                done, _ = await asyncio.wait({poll, message}, return_when=asyncio.FIRST_COMPLETED)
                if message in done:
                    # gone or cancelled while queued: free the place in the queue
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
                session.number = self._take_number()
                session.address = await self._host.create(session.number, session.id)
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
        try:
            while session.id in self._sessions and session.ws is ws:
                message = await inbox.get()
                if message is None:
                    return
                if message.get("type") == "end":
                    await self._end(session, "ended by its holder")
                elif message.get("type") == "extend":
                    await self._extend(session, float(message.get("minutes", 0)))
                else:
                    error = f"unknown type {message.get('type')}"
                    await ws.send_json({"type": "error", "error": error})
        finally:
            # aiohttp cancels the handler when the connection drops; the session then waits
            # for a resume until the keeper ends it
            if session.ws is ws:
                session.ws = None
                session.detached = self._clock()

    async def _extend(self, session: Session, minutes: float) -> None:
        """Push the end back unless a queued request wants one of the session's resources."""
        assert session.ws is not None
        queue = (await self._broker.status())["queue"]
        wanted = {name for lease in queue for name in lease["names"]} & set(session.names)
        if minutes <= 0 or wanted:
            reason = f"{', '.join(sorted(wanted))} wanted" if wanted else "minutes must be above 0"
            await session.ws.send_json({"type": "error", "error": f"cannot extend: {reason}"})
            return
        session.ends += minutes * 60
        session.warned = False
        cert = await self._certificate(session)
        await session.ws.send_json({"type": "extended", "ends": session.ends, "cert": cert})

    async def _keep(self) -> None:
        """Heartbeat every session's lease, warn before its end and end it when it is over."""
        while True:
            await asyncio.sleep(TICK_S)
            for session in self.sessions:
                await self._tick(session)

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
                except OSError:
                    # labd unreachable: try again next tick, within the lease's ttl
                    pass

    async def _end(self, session: Session, reason: str) -> None:
        """Destroy the session's container, release its lease and tell its connection.

        Ending twice is harmless.
        """
        if self._sessions.pop(session.id, None) is None:
            return
        LOGGER.info("session %s of %s ended: %s", session.id, session.owner, reason)
        if self._host is not None and session.number is not None:
            await self._destroy(session.number)
        with contextlib.suppress(BrokerError, OSError):
            await self._broker.release(session.id)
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

    def _take_number(self) -> int:
        """Reserve the lowest free container number."""
        free = sorted(set(range(1, MAX_SESSIONS + 1)) - self._numbers)
        if not free:
            msg = "every session container is in use"
            raise SessionHostError(msg)
        self._numbers.add(free[0])
        return free[0]

    async def _destroy(self, number: int) -> None:
        """Destroy a session container and free its number; a failure is only logged."""
        assert self._host is not None
        try:
            await self._host.destroy(number)
            self._numbers.discard(number)
        except SessionHostError as err:
            LOGGER.warning("%s", err)

    async def _start_keeper(self, _app: web.Application) -> None:
        """Destroy containers a previous run left, then start the keeper."""
        if self._host is not None:
            # their sessions ended with that run; their leases expire on their own
            for number in await self._host.numbers():
                self._numbers.add(number)
                await self._destroy(number)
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
    "--helper",
    default="root@10.50.0.1",
    show_default=True,
    help="Where the host's lab-session helper runs.",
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


def _hardware(names: Iterable[str]) -> bool:
    """Return whether any of the names is bench hardware."""
    return any(name.split(":", 1)[0] in HARDWARE_KINDS for name in names)


def _ready(session: Session, cert: str | None) -> dict[str, Any]:
    """Return the `ready` message: the session, and how to reach its container."""
    message: dict[str, Any] = {"type": "ready", "session": session.id, "ends": session.ends}
    if session.address is not None:
        message |= {"host": session.address, "user": "lab", "jump_user": "jump", "cert": cert}
    return message
