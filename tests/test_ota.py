"""The OTA client against a fake ESPHome device that speaks the plain protocol."""

import asyncio
import hashlib
from collections.abc import AsyncIterator

import pytest

from labctl import ota

IMAGE = bytes(range(256)) * 100


class FakeDevice:
    """The OTA side of an ESPHome device without a password, that stores what it receives."""

    def __init__(self, version: int = 2, auth: int = ota.AUTH_OK, end: int = ota.END_OK) -> None:
        """Answer with this protocol version, auth reply and update end reply."""
        self.version = version
        self.auth = auth
        self.end = end
        self.received = b""
        self.features = -1
        self.acked = False
        self.done = asyncio.Event()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Take one update, as ESPHome's OTA component does."""
        try:
            assert await reader.readexactly(5) == ota.MAGIC
            writer.write(bytes([ota.OK, self.version]))
            self.features = (await reader.readexactly(1))[0]
            writer.write(bytes([ota.HEADER_OK, self.auth]))
            if self.auth != ota.AUTH_OK:
                return
            size = int.from_bytes(await reader.readexactly(4), "big")
            writer.write(bytes([ota.PREPARE_OK]))
            md5 = (await reader.readexactly(32)).decode()
            writer.write(bytes([ota.MD5_OK]))
            while len(self.received) < size:
                block = await reader.readexactly(min(ota.BLOCK_SIZE, size - len(self.received)))
                self.received += block
                if self.version >= 2:
                    writer.write(bytes([ota.CHUNK_OK]))
            ok = hashlib.md5(self.received).hexdigest() == md5
            writer.write(bytes([ota.RECEIVE_OK, self.end if ok else 0x8B]))
            self.acked = (await reader.readexactly(1))[0] == ota.OK
        finally:
            writer.close()
            self.done.set()


@pytest.fixture
async def device() -> AsyncIterator[tuple[FakeDevice, int]]:
    """Return a fake device and the port it listens on."""
    fake = FakeDevice()
    server = await asyncio.start_server(lambda r, w: fake.handle(r, w), "127.0.0.1", 0)
    async with server:
        yield fake, server.sockets[0].getsockname()[1]


@pytest.mark.parametrize("version", [1, 2])
async def test_upload(device: tuple[FakeDevice, int], version: int) -> None:
    """The device gets the whole image with its checksum, without features, and the end ack."""
    fake, port = device
    fake.version = version
    await ota.upload("127.0.0.1", IMAGE, port)
    await asyncio.wait_for(fake.done.wait(), 1)
    assert fake.received == IMAGE
    assert fake.features == 0
    assert fake.acked


async def test_password_refused(device: tuple[FakeDevice, int]) -> None:
    """A device that asks for a password is refused before anything is sent."""
    fake, port = device
    fake.auth = 0x02
    with pytest.raises(ota.OtaError, match="OTA password"):
        await ota.upload("127.0.0.1", IMAGE, port)
    assert fake.received == b""


async def test_device_error(device: tuple[FakeDevice, int]) -> None:
    """An error code the device answers with names the failure."""
    fake, port = device
    fake.end = 0x84
    with pytest.raises(ota.OtaError, match="could not finish the update"):
        await ota.upload("127.0.0.1", IMAGE, port)


async def test_closed_connection() -> None:
    """A device that hangs up mid-protocol is an OtaError."""

    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readexactly(5)
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(ota.OtaError, match="closed the connection"):
            await ota.upload("127.0.0.1", IMAGE, port)


async def test_device_that_stops_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device that stops reading the image fails the upload in time, aborting its connection."""
    monkeypatch.setattr(ota, "UPLOAD_TIMEOUT_S", 0.5)
    monkeypatch.setattr(ota, "CLOSE_TIMEOUT_S", 0.1)
    release = asyncio.Event()
    aborted: list[bool] = []
    connect = asyncio.open_connection

    async def watched(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await connect(host, port)
        abort = writer.transport.abort

        def spy() -> None:
            aborted.append(True)
            abort()

        monkeypatch.setattr(writer.transport, "abort", spy)
        return reader, writer

    monkeypatch.setattr(asyncio, "open_connection", watched)

    async def stall(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # a protocol 1 device takes the header, then reads none of the image
        await reader.readexactly(5)
        writer.write(bytes([ota.OK, 1]))
        await reader.readexactly(1)
        writer.write(bytes([ota.HEADER_OK, ota.AUTH_OK]))
        await reader.readexactly(4)
        writer.write(bytes([ota.PREPARE_OK]))
        await reader.readexactly(32)
        writer.write(bytes([ota.MD5_OK]))
        await release.wait()
        writer.close()

    server = await asyncio.start_server(stall, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            # more than the socket buffers hold, so the client's writes stall
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ota.upload("127.0.0.1", bytes(32 * 1024 * 1024), port), 5)
            assert loop.time() - start < 2
            assert aborted == [True]
        finally:
            release.set()
