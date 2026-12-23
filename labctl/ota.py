"""A client for ESPHome's plain OTA protocol: an app image onto a device without an OTA password.

It speaks the protocol as ESPHome's `espota2` does with no features: no compression, no Noise and
no extended protocol, which every ESPHome device takes unless its OTA requires encryption.
"""

from __future__ import annotations

import asyncio
import hashlib

PORT = 3232
MAGIC = bytes([0x6C, 0x26, 0xF7, 0x5C, 0x45])
# protocol 2 acknowledges every block of the image
VERSIONS = (1, 2)
BLOCK_SIZE = 8192
CONNECT_TIMEOUT_S = 10.0
# the whole upload after the connect: a VPE took a 3.2 MB image in about 25 s, so this leaves room
# for a 16 MB one
UPLOAD_TIMEOUT_S = 300.0
CLOSE_TIMEOUT_S = 5.0

OK = 0x00
HEADER_OK = 0x40
AUTH_OK = 0x41
PREPARE_OK = 0x42
MD5_OK = 0x43
RECEIVE_OK = 0x44
END_OK = 0x45
CHUNK_OK = 0x47
# the device answers 0x01 or 0x02 when it wants a password
REQUEST_AUTH = (0x01, 0x02)
ERRORS = {
    0x80: "wrong magic bytes",
    0x81: "could not prepare the update",
    0x82: "wrong password",
    0x83: "writing the flash failed",
    0x84: "could not finish the update",
    0x85: "invalid bootstrapping",
    0x86: "wrong current flash config",
    0x87: "wrong new flash config",
    0x88: "not enough space",
    0x89: "not enough space",
    0x8A: "no update partition",
    0x8B: "MD5 mismatch",
    0x8C: "not enough space",
    0x8D: "invalid signature",
    0x8E: "unsupported OTA type",
    0x93: "version downgrade refused",
    0x94: "the device requires OTA encryption",
    0x95: "another update is running",
    0xFF: "unknown error",
}


class OtaError(Exception):
    """The device refused the update, or answered out of protocol."""


async def upload(host: str, image: bytes, port: int = PORT) -> None:
    """Upload an app image to the ESPHome device at `host`; it reboots into it once this returns.

    Raises OtaError when the device refuses or fails the update, and OSError or TimeoutError when
    it cannot be reached, or stops answering or reading within `UPLOAD_TIMEOUT_S`.
    """
    async with asyncio.timeout(CONNECT_TIMEOUT_S):
        reader, writer = await asyncio.open_connection(host, port)
    try:
        async with asyncio.timeout(UPLOAD_TIMEOUT_S):
            writer.write(MAGIC)
            status, version = await _read(reader, 2)
            _expect(status, OK, "magic bytes")
            if version not in VERSIONS:
                msg = f"unsupported OTA version {version}"
                raise OtaError(msg)
            # no features: plain uploads only
            writer.write(bytes([0]))
            _expect((await _read(reader, 1))[0], HEADER_OK, "features")
            auth = (await _read(reader, 1))[0]
            if auth in REQUEST_AUTH:
                msg = "the device wants an OTA password, which the lab does not support"
                raise OtaError(msg)
            _expect(auth, AUTH_OK, "auth")
            writer.write(len(image).to_bytes(4, "big"))
            _expect((await _read(reader, 1))[0], PREPARE_OK, "size")
            writer.write(hashlib.md5(image).hexdigest().encode())
            _expect((await _read(reader, 1))[0], MD5_OK, "checksum")
            for offset in range(0, len(image), BLOCK_SIZE):
                writer.write(image[offset : offset + BLOCK_SIZE])
                await writer.drain()
                if version >= 2:
                    _expect((await _read(reader, 1))[0], CHUNK_OK, "image block")
            _expect((await _read(reader, 1))[0], RECEIVE_OK, "image")
            _expect((await _read(reader, 1))[0], END_OK, "update end")
            writer.write(bytes([OK]))
            await writer.drain()
    finally:
        writer.close()
        try:
            async with asyncio.timeout(CLOSE_TIMEOUT_S):
                await writer.wait_closed()
        # TimeoutError is an OSError too, so it goes first
        except TimeoutError:
            # the bytes a device stopped reading keep the connection from closing
            writer.transport.abort()
        except OSError:
            # the device closes the connection as it reboots
            pass


async def _read(reader: asyncio.StreamReader, size: int) -> bytes:
    """Read `size` bytes of a reply; an error code the device sends instead raises OtaError."""
    try:
        first = await reader.readexactly(1)
        _check(first[0])
        return first + await reader.readexactly(size - 1)
    except asyncio.IncompleteReadError as err:
        msg = "the device closed the connection"
        raise OtaError(msg) from err


def _check(code: int) -> None:
    """Raise OtaError for an error code."""
    if code >= 0x80:
        msg = f"the device refused the update: {ERRORS.get(code, f'error {code:#04x}')}"
        raise OtaError(msg)


def _expect(code: int, wanted: int, step: str) -> None:
    """Raise OtaError when the device answered a step with something else than `wanted`."""
    if code != wanted:
        msg = f"unexpected answer {code:#04x} to the {step}"
        raise OtaError(msg)
