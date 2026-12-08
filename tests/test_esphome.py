"""lab-esphome against fake ESPHome devices: their keys and the keepalive."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

pytest.importorskip("aioesphomeapi")

from aioesphomeapi.core import ZERO_NOISE_PSK, InvalidEncryptionKeyAPIError  # noqa: E402

from labctl import esphome  # noqa: E402

HOST = "10.50.0.86"


class FakeDevice:
    """An ESPHome device that takes connections with its key, or without one while it has none."""

    def __init__(self, key: str | None = None) -> None:
        """Start with `key`, or none."""
        self.key = key
        # the PSK of the connection each key was set over
        self.set_over: list[str | None] = []


class FakeClient:
    """aioesphomeapi's APIClient, on FakeDevice."""

    device = FakeDevice()

    def __init__(self, host: str, port: int, password: str | None, **kwargs: Any) -> None:
        """Remember the PSK it connects with."""
        self.noise_psk: str | None = kwargs.get("noise_psk")

    async def connect(self, login: bool = False) -> None:
        """Connect when the PSK fits the device."""
        allowed = (None, ZERO_NOISE_PSK) if self.device.key is None else (self.device.key,)
        if self.noise_psk not in allowed:
            msg = "Invalid encryption key"
            raise InvalidEncryptionKeyAPIError(msg)

    async def device_info(self) -> SimpleNamespace:
        """Return a device that takes its first key over the all-zero PSK."""
        return SimpleNamespace(api_encryption_supported=True, api_encryption_provisionable=True)

    async def noise_encryption_set_key(self, key: bytes) -> bool:
        """Store the key."""
        self.device.key = key.decode()
        self.device.set_over.append(self.noise_psk)
        return True

    async def disconnect(self) -> None:
        """Do nothing."""


@pytest.fixture
def device(monkeypatch: pytest.MonkeyPatch) -> FakeDevice:
    """Return the device every APIClient reaches."""
    FakeClient.device = FakeDevice()
    monkeypatch.setattr(esphome, "APIClient", FakeClient)
    return FakeClient.device


async def test_new_key(tmp_path: Path, device: FakeDevice) -> None:
    """A device without a key gets a new one, over the all-zero PSK, saved for `lab` only."""
    assert await esphome.provision(tmp_path, HOST)
    key_file = esphome.key_file(tmp_path, HOST)
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert device.key == key_file.read_text().strip()
    assert device.set_over == [ZERO_NOISE_PSK]
    assert esphome.devices(tmp_path) == {HOST: device.key}


async def test_saved_key(tmp_path: Path, device: FakeDevice) -> None:
    """A device that lost its key gets the saved one; one that has it is left alone."""
    esphome.key_file(tmp_path, HOST).write_text("saved-key\n")
    assert await esphome.provision(tmp_path, HOST)
    assert device.key == "saved-key"
    assert not await esphome.provision(tmp_path, HOST)
    assert device.set_over == [ZERO_NOISE_PSK]


async def test_other_key(tmp_path: Path, device: FakeDevice) -> None:
    """A device with a key that is not saved is refused, and no key file is written."""
    device.key = "someone-elses"
    with pytest.raises(click.ClickException, match="has a key that is not in"):
        await esphome.provision(tmp_path, HOST)
    assert not esphome.key_file(tmp_path, HOST).exists()


async def test_keep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The keepalive starts a reconnecting connection to each device with a key."""
    started: list[tuple[str | None, Callable[[], Awaitable[None]]]] = []

    class FakeReconnectLogic:
        def __init__(self, client: FakeClient, on_connect: Any, **kwargs: Any) -> None:
            self.client, self.on_connect = client, on_connect

        async def start(self) -> None:
            started.append((self.client.noise_psk, self.on_connect))

    monkeypatch.setattr(esphome, "APIClient", FakeClient)
    monkeypatch.setattr(esphome, "ReconnectLogic", FakeReconnectLogic)
    esphome.key_file(tmp_path, HOST).write_text("key-1\n")
    esphome.key_file(tmp_path, "voice.local").write_text("key-2\n")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(esphome.keep(tmp_path), 0.2)
    assert sorted(psk or "" for psk, _ in started) == ["key-1", "key-2"]
