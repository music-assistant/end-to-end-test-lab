"""Virtual Cast receiver: CastMessage bytes, the receiver and media protocol, queue playback."""

import asyncio
import json
import os
import struct
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

pytest.importorskip("zeroconf")

from labctl import cast_receiver  # noqa: E402
from labctl.cast_receiver import (  # noqa: E402
    BUFFERING,
    CHUNK_BYTES,
    IDLE,
    NS_HEARTBEAT,
    NS_MEDIA,
    NS_RECEIVER,
    PAUSED,
    PLAYING,
    CastReceiver,
    Player,
    decode_message,
    encode_message,
)

NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
# made once with pychromecast 14.1.1's CastMessage.SerializeToString()
CONNECT = bytes.fromhex(
    "0800120873656e6465722d301a0a72656365697665722d30222875726e3a782d636173743a636f6d2e676f6f67"
    "6c652e636173742e74702e636f6e6e656374696f6e280032127b2274797065223a22434f4e4e454354227d"
)
# a payload over 127 bytes, so its length takes two bytes, with a character outside ASCII
TITLE = "Café " + "x" * 120
MEDIA_STATUS = (
    '{"type":"MEDIA_STATUS","requestId":0,"status":[{"media":{"metadata":{"title":"'
    + TITLE
    + '"}}}]}'
)
MEDIA_STATUS_BYTES = bytes.fromhex(
    "0800120a72656365697665722d301a012a222075726e3a782d636173743a636f6d2e676f6f676c652e636173"
    "742e6d65646961280032d2017b2274797065223a224d454449415f535441545553222c227265717565737449"
    "64223a302c22737461747573223a5b7b226d65646961223a7b226d65746164617461223a7b227469746c6522"
    "3a22436166c3a920" + "78" * 120 + "227d7d7d5d7d"
)
TIMEOUT_S = 2.0


class Sender:
    """A Cast sender on a plain TCP connection to the receiver."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Talk over an open connection."""
        self.reader, self.writer = reader, writer

    def send(
        self, namespace: str, payload: dict[str, Any], destination: str = "receiver-0"
    ) -> None:
        """Send one message from sender-0."""
        body = encode_message("sender-0", destination, namespace, json.dumps(payload))
        self.writer.write(struct.pack(">I", len(body)) + body)

    async def receive(self) -> tuple[str, str, str, dict[str, Any]]:
        """Return source, destination, namespace and payload of the next message."""
        async with asyncio.timeout(TIMEOUT_S):
            (length,) = struct.unpack(">I", await self.reader.readexactly(4))
            source, destination, namespace, payload = decode_message(
                await self.reader.readexactly(length)
            )
        return source, destination, namespace, json.loads(payload)


class Decoders:
    """What the fake ffmpeg processes did, and how many chunks each item has."""

    def __init__(self) -> None:
        """Start with no events and short items."""
        self.events: list[tuple[str, str, float]] = []
        self.chunks = 5

    def starts(self) -> list[tuple[str, str, float]]:
        """Return the start events: url and position."""
        return [event for event in self.events if event[0] == "start"]


class FakeDecoder:
    """Stands in for ffmpeg: `chunks` chunks of silence, then the end of the item."""

    def __init__(self, events: list[tuple[str, str, float]], url: str, chunks: int) -> None:
        """Record what happens to the item at `url` in `events`."""
        self.events, self.url, self.left = events, url, chunks

    async def read(self) -> bytes:
        """Return a chunk, or nothing at the end."""
        await asyncio.sleep(0)
        if self.left == 0:
            self.events.append(("end", self.url, 0.0))
            return b""
        self.left -= 1
        return bytes(CHUNK_BYTES)

    async def succeeded(self) -> bool:
        """Report a clean exit."""
        return True

    async def close(self) -> None:
        """Record the stop."""
        self.events.append(("close", self.url, 0.0))


@pytest.fixture
def fifo() -> Iterator[int]:
    """Yield a write descriptor that takes anything at once."""
    fd = os.open(os.devnull, os.O_WRONLY)
    yield fd
    os.close(fd)


@pytest.fixture
def decoders(monkeypatch: pytest.MonkeyPatch) -> Decoders:
    """Replace ffmpeg with FakeDecoder and return the record of what it did."""
    record = Decoders()

    async def start(media: dict[str, Any], position: float) -> FakeDecoder:
        record.events.append(("start", media["contentId"], position))
        return FakeDecoder(record.events, media["contentId"], record.chunks)

    monkeypatch.setattr(cast_receiver._Decoder, "start", start)
    return record


@pytest.fixture
async def sender(fifo: int) -> AsyncIterator[tuple[CastReceiver, Sender]]:
    """Yield a receiver and a sender connected to it."""
    receiver = CastReceiver(fifo)
    server = await asyncio.start_server(receiver.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    sender = Sender(*await asyncio.open_connection("127.0.0.1", port))
    yield receiver, sender
    sender.writer.close()
    await receiver.close()
    server.close()
    await server.wait_closed()


def test_encode_matches_pychromecast() -> None:
    """The messages are byte for byte what pychromecast's protobuf class makes."""
    connect = encode_message("sender-0", "receiver-0", NS_CONNECTION, '{"type":"CONNECT"}')
    assert connect == CONNECT
    assert encode_message("receiver-0", "*", NS_MEDIA, MEDIA_STATUS) == MEDIA_STATUS_BYTES


def test_decode_pychromecast_bytes() -> None:
    """Decoding gives back source, destination, namespace and payload."""
    expected = ("sender-0", "receiver-0", NS_CONNECTION, '{"type":"CONNECT"}')
    assert decode_message(CONNECT) == expected
    assert decode_message(MEDIA_STATUS_BYTES) == ("receiver-0", "*", NS_MEDIA, MEDIA_STATUS)


async def test_receiver_protocol(sender: tuple[CastReceiver, Sender]) -> None:
    """Heartbeat, launch of a known and an unknown app, media status, volume and quit."""
    receiver, cast = sender
    cast.send(NS_HEARTBEAT, {"type": "PING"})
    assert await cast.receive() == ("receiver-0", "sender-0", NS_HEARTBEAT, {"type": "PONG"})

    cast.send(NS_RECEIVER, {"type": "GET_STATUS", "requestId": 1})
    _, _, namespace, status = await cast.receive()
    assert (namespace, status["requestId"], status["status"]["applications"]) == (
        NS_RECEIVER,
        1,
        [],
    )
    assert status["status"]["volume"]["level"] == 1.0

    # the Sendspin bridge's own app
    cast.send(NS_RECEIVER, {"type": "LAUNCH", "appId": "938CBF87", "requestId": 2})
    _, _, _, error = await cast.receive()
    assert error == {"type": "LAUNCH_ERROR", "reason": "NOT_FOUND", "requestId": 2}

    cast.send(NS_RECEIVER, {"type": "LAUNCH", "appId": "C35B0678", "requestId": 3})
    _, _, _, status = await cast.receive()
    [app] = status["status"]["applications"]
    assert app["appId"] == "C35B0678"
    assert {ns["name"] for ns in app["namespaces"]} >= {NS_MEDIA}

    cast.send(NS_MEDIA, {"type": "GET_STATUS", "requestId": 4}, app["transportId"])
    source, _, namespace, media = await cast.receive()
    assert (source, namespace, media["requestId"], media["status"]) == (
        app["transportId"],
        NS_MEDIA,
        4,
        [],
    )

    cast.send(NS_RECEIVER, {"type": "SET_VOLUME", "volume": {"level": 0.4}, "requestId": 5})
    _, _, _, status = await cast.receive()
    assert status["status"]["volume"]["level"] == 0.4
    assert receiver.player.gain == 0.4
    cast.send(NS_RECEIVER, {"type": "SET_VOLUME", "volume": {"muted": True}, "requestId": 6})
    _, _, _, status = await cast.receive()
    assert status["status"]["volume"]["muted"] is True
    assert receiver.player.gain == 0.0

    cast.send(NS_RECEIVER, {"type": "STOP", "requestId": 7})
    _, _, _, status = await cast.receive()
    assert status["status"]["applications"] == []


async def test_request_id_goes_to_its_sender(sender: tuple[CastReceiver, Sender]) -> None:
    """A status that answers a request carries its id to the sender that asked, 0 to another."""
    _, cast = sender
    other = await _second_sender(cast)
    try:
        cast.send(NS_RECEIVER, {"type": "GET_STATUS", "requestId": 5})
        assert (await cast.receive())[3]["requestId"] == 5
        assert (await other.receive())[3]["requestId"] == 0
    finally:
        other.writer.close()


async def test_commands_run_one_at_a_time(
    sender: tuple[CastReceiver, Sender], decoders: Decoders
) -> None:
    """Loads from two senders at once leave one playback running, which a stop ends."""
    receiver, cast = sender
    other = await _second_sender(cast)
    decoders.chunks = 1_000_000
    try:
        cast.send(NS_MEDIA, {"type": "LOAD", "media": {"contentId": "a", "duration": 60.0}})
        await _until(lambda: receiver.player.state == PLAYING)
        # both loads stop the playback of a, and each starts its own
        cast.send(NS_MEDIA, {"type": "LOAD", "media": {"contentId": "b", "duration": 60.0}})
        other.send(NS_MEDIA, {"type": "LOAD", "media": {"contentId": "c", "duration": 60.0}})
        await _until(lambda: len(decoders.starts()) == 3)
        cast.send(NS_MEDIA, {"type": "STOP"})
        await _until(lambda: receiver.player.state == IDLE)
        closed = [url for kind, url, _ in decoders.events if kind == "close"]
        assert sorted(closed) == ["a", "b", "c"]
    finally:
        other.writer.close()


async def test_queue_plays_through(fifo: int, decoders: Decoders) -> None:
    """An inserted item starts ahead of the end of the current one and plays next to the end."""
    player = Player(fifo, lambda: None)
    await player.load({"contentId": "a", "duration": 1.0}, 0.0)
    player.insert([{"media": {"contentId": "b", "duration": 1.0}}], None)
    await _until(lambda: player.state == IDLE)
    assert player.idle_reason == "FINISHED"
    assert decoders.starts() == [("start", "a", 0.0), ("start", "b", 0.0)]
    events = decoders.events
    assert events.index(("start", "b", 0.0)) < events.index(("end", "a", 0.0))
    [status] = player.status()
    assert status["currentItemId"] == status["items"][1]["itemId"]


async def test_null_metadata_left_out(fifo: int, decoders: Decoders) -> None:
    """The status leaves out the metadata fields the sender sent as null."""
    player = Player(fifo, lambda: None)
    try:
        await player.load({"contentId": "a", "metadata": {"title": "A", "images": None}}, 0.0)
        [status] = player.status()
        assert status["media"]["metadata"] == {"title": "A"}
    finally:
        await player.reset()


async def test_pause_play_and_seek_fetch_again(fifo: int, decoders: Decoders) -> None:
    """A pause stops the fetch; a resume or seek fetches from the position, playing or paused."""
    decoders.chunks = 1_000_000
    player = Player(fifo, lambda: None)
    try:
        await player.load({"contentId": "a", "duration": 60.0}, 0.0)
        await _until(lambda: player.state == PLAYING and player.position > 0.1)
        await player.pause()
        assert (player.state, decoders.events[-1]) == (PAUSED, ("close", "a", 0.0))
        paused_at = player.position

        await player.play()
        assert player.state == BUFFERING
        await _until(lambda: player.state == PLAYING)
        assert decoders.starts()[-1] == ("start", "a", paused_at)

        await player.seek(40.0, None)
        await _until(lambda: player.state == PLAYING)
        assert decoders.starts()[-1] == ("start", "a", 40.0)

        await player.pause()
        started = len(decoders.starts())
        await player.seek(20.0, None)
        assert (player.state, player.position) == (PAUSED, 20.0)
        assert len(decoders.starts()) == started
        await player.play()
        await _until(lambda: player.state == PLAYING)
        assert decoders.starts()[-1] == ("start", "a", 20.0)

        await player.seek(30.0, "PLAYBACK_PAUSE")
        assert (player.state, player.position) == (PAUSED, 30.0)
    finally:
        await player.reset()


async def test_close_mid_item() -> None:
    """Closing a decoder whose output is not read to the end returns at once."""
    flood = "import sys; sys.stdout.buffer.write(bytes(10_000_000))"
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", flood, stdout=asyncio.subprocess.PIPE
    )
    decoder = cast_receiver._Decoder(process)
    assert len(await decoder.read()) == CHUNK_BYTES
    # the pipe and the reader's buffer fill up, so the reader stops reading
    await asyncio.sleep(0.2)
    async with asyncio.timeout(TIMEOUT_S):
        await decoder.close()


async def _second_sender(cast: Sender) -> Sender:
    """Connect another sender to the receiver `cast` talks to, once the receiver serves it."""
    host, port = cast.writer.get_extra_info("peername")[:2]
    other = Sender(*await asyncio.open_connection(host, port))
    # the heartbeat answer shows the receiver reads the new connection
    other.send(NS_HEARTBEAT, {"type": "PING"})
    await other.receive()
    return other


async def _until(condition: Callable[[], bool]) -> None:
    """Wait until `condition` holds."""
    async with asyncio.timeout(TIMEOUT_S):
        while not condition():
            await asyncio.sleep(0.01)
