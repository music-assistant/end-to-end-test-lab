"""Virtual Google Cast speaker: mDNS, eureka_info and CASTV2 over TLS, playing into a FIFO."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import logging
import os
import signal
import socket
import ssl
import struct
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
from aiohttp import web
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

LOGGER = logging.getLogger(__name__)

CAST_PORT = 8009
HTTP_PORT = 8008
HTTPS_PORT = 8443
SERVICE_TYPE = "_googlecast._tcp.local."
# a model pychromecast does not know, so the server asks eureka_info what the device is
MODEL = "Lab Cast Receiver"
# to the server a Google device is a Cast player of its own, one that seeks in a file itself
MANUFACTURER = "Google Inc."
NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
NS_MEDIA = "urn:x-cast:com.google.cast.media"
# the Music Assistant app's own namespace; the server sends nothing on it to an audio device
NS_MUSIC_ASSISTANT = "urn:x-cast:io.music-assistant.cast"
RECEIVER_ID = "receiver-0"
# app id: display name and namespaces of the apps the receiver runs
APPS = {
    "C35B0678": ("Music Assistant", (NS_MEDIA, NS_MUSIC_ASSISTANT)),
    "CC1AD845": ("Default Media Receiver", (NS_MEDIA,)),
}
# PAUSE, SEEK, QUEUE_NEXT and QUEUE_PREV
SUPPORTED_MEDIA_COMMANDS = 1 | 2 | 64 | 128
HLS_CONTENT_TYPE = "application/vnd.apple.mpegurl"
IDLE, BUFFERING, PLAYING, PAUSED = "IDLE", "BUFFERING", "PLAYING", "PAUSED"
SAMPLE_RATE = 48000
CHANNELS = 2
FRAME_BYTES = CHANNELS * 2
BYTES_PER_SECOND = SAMPLE_RATE * FRAME_BYTES
CHUNK_BYTES = BYTES_PER_SECOND // 50
# this receiver's own choice: the server asks for no preload (preloadTime 0 in QUEUE_INSERT)
PRELOAD_S = 5.0


def encode_message(source: str, destination: str, namespace: str, payload: str) -> bytes:
    """Return a CastMessage with a UTF-8 payload as protobuf bytes, without its length prefix."""
    return b"".join(
        (
            _varint_field(1, 0),  # protocol_version CASTV2_1_0
            _bytes_field(2, source.encode()),
            _bytes_field(3, destination.encode()),
            _bytes_field(4, namespace.encode()),
            _varint_field(5, 0),  # payload_type STRING
            _bytes_field(6, payload.encode()),
        )
    )


def decode_message(data: bytes) -> tuple[str, str, str, str]:
    """Return source, destination, namespace and UTF-8 payload of a CastMessage's protobuf bytes."""
    fields: dict[int, bytes] = {}
    pos = 0
    while pos < len(data):
        key, pos = _read_varint(data, pos)
        if key & 7 == 0:
            _, pos = _read_varint(data, pos)
        elif key & 7 == 2:
            length, pos = _read_varint(data, pos)
            fields[key >> 3] = data[pos : pos + length]
            pos += length
        else:
            msg = f"wire type {key & 7} in a CastMessage"
            raise ValueError(msg)
    source, destination, namespace, payload = (fields.get(n, b"").decode() for n in (2, 3, 4, 6))
    return source, destination, namespace, payload


class CastReceiver:
    """A Cast device: its running app and volume, and the senders connected to it."""

    def __init__(self, fifo: int) -> None:
        """Play into the FIFO open for writing at `fifo`."""
        self.player = Player(fifo, self._report_media)
        self.volume = 1.0
        self.muted = False
        self._app: dict[str, Any] | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._lock = asyncio.Lock()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer one sender's messages until it disconnects."""
        self._writers.add(writer)
        try:
            while True:
                (length,) = struct.unpack(">I", await reader.readexactly(4))
                message = decode_message(await reader.readexactly(length))
                try:
                    # one message at a time over all senders, so commands cannot interleave
                    async with self._lock:
                        await self._handle(writer, *message)
                except Exception:
                    LOGGER.exception("failed to handle %s", message)
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def close(self) -> None:
        """Stop playback and disconnect every sender."""
        await self.player.reset()
        for writer in self._writers:
            writer.close()

    async def _handle(
        self,
        writer: asyncio.StreamWriter,
        sender: str,
        receiver: str,
        namespace: str,
        payload: str,
    ) -> None:
        """Act on a message from `writer`; the status it answers with goes to every sender."""
        data = json.loads(payload)
        kind = data.get("type")
        request_id = data.get("requestId", 0)
        if namespace == NS_HEARTBEAT and kind == "PING":
            self._send(writer, receiver, sender, NS_HEARTBEAT, {"type": "PONG"})
        elif namespace == NS_RECEIVER:
            if kind == "LAUNCH" and data.get("appId") not in APPS:
                error = {"type": "LAUNCH_ERROR", "reason": "NOT_FOUND", "requestId": request_id}
                self._send(writer, RECEIVER_ID, sender, NS_RECEIVER, error)
                return
            await self._on_receiver(kind, data)
            self._report_receiver(writer, request_id)
        elif namespace == NS_MEDIA:
            await self._on_media(kind, data)
            self._report_media(writer, request_id)

    async def _on_receiver(self, kind: str, data: dict[str, Any]) -> None:
        """Launch or quit an app, or set the volume."""
        if kind == "LAUNCH":
            app_id = data["appId"]
            if self._app is not None and self._app["appId"] == app_id:
                return
            await self.player.reset()
            name, namespaces = APPS[app_id]
            session = str(uuid.uuid4())
            self._app = {
                "appId": app_id,
                "displayName": name,
                "isIdleScreen": False,
                "namespaces": [{"name": namespace} for namespace in namespaces],
                "sessionId": session,
                "statusText": name,
                "transportId": session,
            }
            LOGGER.info("launched %s", name)
        elif kind == "STOP":
            await self.player.reset()
            self._app = None
            LOGGER.info("quit the app")
        elif kind == "SET_VOLUME":
            volume = data.get("volume", {})
            self.volume = min(max(float(volume.get("level", self.volume)), 0.0), 1.0)
            self.muted = bool(volume.get("muted", self.muted))
            self.player.gain = 0.0 if self.muted else self.volume
            LOGGER.info("volume %.2f%s", self.volume, ", muted" if self.muted else "")

    async def _on_media(self, kind: str, data: dict[str, Any]) -> None:
        """Run a media command; any other request only gets the status."""
        if kind != "GET_STATUS":
            LOGGER.info("media %s", kind)
        match kind:
            case "LOAD":
                await self.player.load(data["media"], float(data.get("currentTime") or 0.0))
            case "PLAY":
                await self.player.play()
            case "PAUSE":
                await self.player.pause()
            case "STOP":
                await self.player.stop()
            case "SEEK":
                await self.player.seek(float(data["currentTime"]), data.get("resumeState"))
            case "QUEUE_INSERT":
                self.player.insert(data["items"], data.get("insertBefore"))
            case "QUEUE_UPDATE":
                await self.player.jump(int(data.get("jump", 0)))

    def _report_receiver(
        self, requester: asyncio.StreamWriter | None = None, request_id: int = 0
    ) -> None:
        """Send the receiver status to every sender, with `request_id` to `requester` only."""
        status = {
            "applications": [self._app] if self._app is not None else [],
            "volume": {
                "controlType": "attenuation",
                "level": self.volume,
                "muted": self.muted,
                "stepInterval": 0.05,
            },
        }
        payload = {"type": "RECEIVER_STATUS", "status": status}
        self._broadcast(RECEIVER_ID, NS_RECEIVER, payload, requester, request_id)

    def _report_media(
        self, requester: asyncio.StreamWriter | None = None, request_id: int = 0
    ) -> None:
        """Send the app's media status to every sender, with `request_id` to `requester` only."""
        source = self._app["transportId"] if self._app is not None else RECEIVER_ID
        payload = {"type": "MEDIA_STATUS", "status": self.player.status()}
        self._broadcast(source, NS_MEDIA, payload, requester, request_id)

    def _broadcast(
        self,
        source: str,
        namespace: str,
        payload: dict[str, Any],
        requester: asyncio.StreamWriter | None,
        request_id: int,
    ) -> None:
        """Send a status to every connected sender; request ids belong to the sender that asked."""
        for writer in self._writers:
            answer = request_id if writer is requester else 0
            self._send(writer, source, "*", namespace, payload | {"requestId": answer})

    def _send(
        self,
        writer: asyncio.StreamWriter,
        source: str,
        destination: str,
        namespace: str,
        payload: dict[str, Any],
    ) -> None:
        """Send one message, framed with its length."""
        if writer.is_closing():
            return
        body = encode_message(source, destination, namespace, json.dumps(payload))
        writer.write(struct.pack(">I", len(body)) + body)


class Player:
    """Plays a media session's queue into the FIFO, one ffmpeg per item, at the volume set.

    An item with a length is a file to the server: a pause drops its connection, and a resume or
    a seek fetches it again from that position.
    """

    def __init__(self, fifo: int, on_change: Callable[[], None]) -> None:
        """Write to the open FIFO `fifo`; `on_change` reports a change of its own to the senders."""
        self.gain = 1.0
        self.session_id: int | None = None
        self.items: list[dict[str, Any]] = []
        self.index = 0
        self.state = IDLE
        self.idle_reason: str | None = None
        # seconds into the current item of the audio written so far
        self.position = 0.0
        self._fifo = fifo
        self._on_change = on_change
        self._task: asyncio.Task[None] | None = None
        self._session_ids = itertools.count(1)
        self._item_ids = itertools.count(1)

    def status(self) -> list[dict[str, Any]]:
        """Return the status list of a MEDIA_STATUS: empty without a media session."""
        if self.session_id is None:
            return []
        item = self.items[self.index]
        status = {
            "mediaSessionId": self.session_id,
            "playbackRate": 1,
            "playerState": self.state,
            "currentTime": round(self.position, 3),
            "supportedMediaCommands": SUPPORTED_MEDIA_COMMANDS,
            "volume": {"level": 1, "muted": False},
            "currentItemId": item["itemId"],
            "media": item["media"],
            # the server queues the next item after the current one, unless it is queued already
            "items": self.items,
        }
        if self.idle_reason is not None:
            status["idleReason"] = self.idle_reason
        return [status]

    async def load(self, media: dict[str, Any], position: float) -> None:
        """Start a media session with one item and play it from `position`."""
        await self._halt()
        self.session_id = next(self._session_ids)
        self.items = [self._item(media)]
        self.index = 0
        self._start(position)

    def insert(self, items: list[dict[str, Any]], before: int | None) -> None:
        """Insert queue items before the item with id `before`, or at the end."""
        if self.session_id is None:
            return
        new = [self._item(item["media"]) for item in items]
        for item in new:
            LOGGER.info("queued %s", item["media"]["contentId"])
        ids = [item["itemId"] for item in self.items]
        at = ids.index(before) if before in ids else len(ids)
        self.items[at:at] = new
        if at <= self.index:
            self.index += len(new)

    async def play(self) -> None:
        """Resume a paused item from where it paused."""
        if self.state == PAUSED:
            self._start(self.position)

    async def pause(self) -> None:
        """Stop fetching and keep the position."""
        if self.state in (BUFFERING, PLAYING):
            await self._halt()
            self.state = PAUSED
            LOGGER.info("paused at %.1f s", self.position)

    async def seek(self, position: float, resume_state: str | None) -> None:
        """Go to `position`, playing or paused as before unless `resume_state` names one."""
        if self.state == IDLE:
            return
        if resume_state is None:
            playing = self.state != PAUSED
        else:
            playing = resume_state == "PLAYBACK_START"
        await self._halt()
        if playing:
            self._start(position)
        else:
            self.position = position
            self.state = PAUSED

    async def jump(self, offset: int) -> None:
        """Play the item `offset` places from the current one, if the queue has it."""
        index = self.index + offset
        if self.session_id is None or not 0 <= index < len(self.items):
            return
        await self._halt()
        self.index = index
        self._start(0.0)

    async def stop(self) -> None:
        """Stop playing; the session stays, idle, until the next load."""
        if self.state != IDLE:
            await self._halt()
            self.state = IDLE
            self.idle_reason = "CANCELLED"

    async def reset(self) -> None:
        """Stop playing and end the media session, as quitting the app does."""
        await self._halt()
        self.session_id = None
        self.items = []
        self.index = 0
        self.state = IDLE
        self.idle_reason = None

    def _item(self, media: dict[str, Any]) -> dict[str, Any]:
        """Return a queue item of the media with an id of its own."""
        # pychromecast fails on null images, which real receivers leave out of their status
        if metadata := media.get("metadata"):
            media = media | {"metadata": {k: v for k, v in metadata.items() if v is not None}}
        return {"itemId": next(self._item_ids), "media": media}

    def _start(self, position: float) -> None:
        """Play from the current item at `position` on."""
        LOGGER.info(
            "fetching %s from %.1f s", self.items[self.index]["media"]["contentId"], position
        )
        self.position = position
        self.state = BUFFERING
        self.idle_reason = None
        self._task = asyncio.create_task(self._play())

    async def _halt(self) -> None:
        """Stop the playback task and its ffmpeg processes."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _play(self) -> None:
        """Play the queue from the current item to its end; the next item starts ahead of time."""
        decoder: _Decoder | None = None
        upcoming: tuple[int, _Decoder] | None = None
        try:
            decoder = await _Decoder.start(self.items[self.index]["media"], self.position)
            while True:
                if chunk := await decoder.read():
                    await self._write(chunk)
                    upcoming = upcoming or await self._preload()
                    continue
                if not await decoder.succeeded():
                    self._end("ERROR")
                    return
                if self.index + 1 == len(self.items):
                    self._end("FINISHED")
                    return
                self.index += 1
                self.position = 0.0
                item = self.items[self.index]
                # the queue can have changed since the next item was fetched
                if upcoming is not None and upcoming[0] != item["itemId"]:
                    await upcoming[1].close()
                    upcoming = None
                if upcoming is not None:
                    decoder, upcoming = upcoming[1], None
                else:
                    decoder = await _Decoder.start(item["media"], 0.0)
                LOGGER.info("next item %s", item["media"]["contentId"])
                self._on_change()
        except Exception:
            LOGGER.exception("playback failed")
            self._end("ERROR")
        finally:
            for running in (decoder, upcoming[1] if upcoming else None):
                if running is not None:
                    await running.close()

    async def _preload(self) -> tuple[int, _Decoder] | None:
        """Start the next item's ffmpeg once the current item ends within PRELOAD_S."""
        duration = self.items[self.index]["media"].get("duration")
        if self.index + 1 == len(self.items) or not duration:
            return None
        if duration - self.position > PRELOAD_S:
            return None
        item = self.items[self.index + 1]
        LOGGER.info("fetching %s ahead", item["media"]["contentId"])
        return item["itemId"], await _Decoder.start(item["media"], 0.0)

    async def _write(self, chunk: bytes) -> None:
        """Write PCM at the set volume to the FIFO, reporting playing at the first chunk."""
        if self.state != PLAYING:
            self.state = PLAYING
            self._on_change()
        if self.gain != 1.0:
            chunk = (np.frombuffer(chunk, "<i2") * self.gain).astype("<i2").tobytes()
        await asyncio.to_thread(_write_all, self._fifo, chunk)
        self.position += len(chunk) / BYTES_PER_SECOND

    def _end(self, reason: str) -> None:
        """Report the end of playback for `reason`."""
        self.state = IDLE
        self.idle_reason = reason
        LOGGER.info("idle: %s", reason)
        self._on_change()


def main(argv: list[str] | None = None) -> None:
    """Run the `lab-cast-receiver` CLI."""
    parser = argparse.ArgumentParser(prog="lab-cast-receiver", description=__doc__)
    parser.add_argument("--name", required=True, help="friendly name, lab-<role>")
    parser.add_argument("--uuid", required=True, type=uuid.UUID, help="device id")
    parser.add_argument("--mac", required=True, help="MAC address eureka_info reports")
    parser.add_argument("output", type=Path, help="FIFO to write")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    tls = _tls_context(args.name)
    asyncio.run(_run(args.name, args.uuid, args.mac, args.output, tls))


async def _run(
    name: str, device_id: uuid.UUID, mac: str, output: Path, tls: ssl.SSLContext
) -> None:
    """Serve senders and announce the device until SIGTERM or SIGINT."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.add_signal_handler(signal.SIGINT, stop.set)
    # returns once the pacer has the FIFO open for reading
    receiver = CastReceiver(await asyncio.to_thread(os.open, output, os.O_WRONLY))
    cast_server = await asyncio.start_server(receiver.serve, port=CAST_PORT, ssl=tls)
    runner = web.AppRunner(_eureka_app(name, device_id, mac), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, port=HTTP_PORT).start()
    await web.TCPSite(runner, port=HTTPS_PORT, ssl_context=tls).start()
    zeroconf = AsyncZeroconf()
    # mDNS names from the model and device id, as on a Google device; senders show `fn`
    info = AsyncServiceInfo(
        SERVICE_TYPE,
        f"{MODEL.replace(' ', '-')}-{device_id.hex}.{SERVICE_TYPE}",
        port=CAST_PORT,
        properties={"id": device_id.hex, "md": MODEL, "fn": name},
        server=f"{device_id}.local.",
        parsed_addresses=[socket.gethostbyname(socket.gethostname())],
    )
    # the first await claims the name, the second sends the announcements
    await (await zeroconf.async_register_service(info))
    LOGGER.info("%s announced, device id %s", name, device_id.hex)
    try:
        await stop.wait()
    finally:
        await (await zeroconf.async_unregister_service(info))
        await zeroconf.async_close()
        await receiver.close()
        cast_server.close()
        await runner.cleanup()


def _eureka_app(name: str, device_id: uuid.UUID, mac: str) -> web.Application:
    """Return the app answering `/setup/eureka_info` as a Google speaker without a display."""
    info = {
        "name": name,
        "mac_address": mac,
        "ssdp_udn": str(device_id),
        "device_info": {
            "manufacturer": MANUFACTURER,
            "model_name": MODEL,
            "capabilities": {"display_supported": False},
        },
        "multizone": {"groups": [], "dynamic_groups": []},
    }

    async def eureka_info(request: web.Request) -> web.Response:
        return web.json_response(info)

    app = web.Application()
    app.router.add_get("/setup/eureka_info", eureka_info)
    return app


def _tls_context(name: str) -> ssl.SSLContext:
    """Return a server context with a throwaway self-signed certificate; senders do not check it."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as directory:
        cert, key = Path(directory, "cert.pem"), Path(directory, "key.pem")
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-days",
                "30",
                "-subj",
                f"/CN={name}",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
        )
        context.load_cert_chain(cert, key)
    return context


class _Decoder:
    """An ffmpeg that fetches one item and decodes it to the FIFO's PCM format."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        """Read the PCM of a started ffmpeg."""
        self._process = process

    @classmethod
    async def start(cls, media: dict[str, Any], position: float) -> _Decoder:
        """Start ffmpeg on the media's url, at `position` in an item with a length."""
        args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
        if media.get("contentType") == HLS_CONTENT_TYPE:
            # the start of a live stream's window, as the sender's currentTime 0 asks
            args += ["-live_start_index", "0"]
        if position and media.get("duration"):
            # fastseek finds the offset in a constant bit rate MP3 from its size: one Range request
            args += ["-fflags", "+fastseek", "-ss", f"{position:.3f}"]
        args += ["-i", media["contentId"], "-f", "s16le", "-ar", str(SAMPLE_RATE)]
        args += ["-ac", str(CHANNELS), "pipe:1"]
        process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE)
        return cls(process)

    async def read(self) -> bytes:
        """Return the next chunk of whole frames; empty once ffmpeg is done."""
        assert self._process.stdout is not None
        try:
            return await self._process.stdout.readexactly(CHUNK_BYTES)
        except asyncio.IncompleteReadError as err:
            return err.partial[: len(err.partial) - len(err.partial) % FRAME_BYTES]

    async def succeeded(self) -> bool:
        """Wait until ffmpeg exits and return whether it ended without an error."""
        return await self._process.wait() == 0

    async def close(self) -> None:
        """Stop ffmpeg if it still runs."""
        with contextlib.suppress(ProcessLookupError):
            self._process.kill()
        # the exit counts once the pipe is closed, so read what ffmpeg left in it to the end
        await self._process.communicate()


def _write_all(fd: int, data: bytes) -> None:
    """Write all of `data` to a blocking file descriptor."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _varint(value: int) -> bytes:
    """Return a protobuf varint."""
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _varint_field(number: int, value: int) -> bytes:
    """Return a protobuf varint field."""
    return _varint(number << 3) + _varint(value)


def _bytes_field(number: int, value: bytes) -> bytes:
    """Return a protobuf length-delimited field."""
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    """Return the varint at `pos` and the position after it."""
    value = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, pos
        shift += 7


if __name__ == "__main__":
    main()
