"""Stop, start, restart and read the log of a role's or service's container (docker engine API)."""

from __future__ import annotations

import math
import os
from datetime import datetime

import aiohttp

DOCKER_SOCKET = "/var/run/docker.sock"
# set on the tests container of a run without an account set only, together with the socket mount
PROJECT_ENV = "LAB_COMPOSE_PROJECT"
# a stop waits out the container's grace period before docker answers
DOCKER_TIMEOUT_S = 60.0


async def restart_role(role: str) -> None:
    """Restart the container of a role or compose service (`ma`) and return once it runs."""
    await _container_action(role, "restart")


async def stop_role(role: str) -> None:
    """Stop the role's container."""
    await _container_action(role, "stop")


async def start_role(role: str) -> None:
    """Start the role's container; a running container is left alone."""
    await _container_action(role, "start")


async def role_log(role: str, since: float) -> list[tuple[float, str]]:
    """Return the container's log lines from `since` on, each with docker's epoch timestamp."""
    name = _container_name(role)
    params = {"stdout": "1", "stderr": "1", "timestamps": "1", "since": str(math.floor(since))}
    timeout = aiohttp.ClientTimeout(total=DOCKER_TIMEOUT_S)
    async with (
        aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=DOCKER_SOCKET), timeout=timeout
        ) as session,
        session.get(f"http://localhost/containers/{name}/logs", params=params) as response,
    ):
        if response.status >= 400:
            text = await response.text()
            raise AssertionError(f"docker logs {name}: {response.status} {text}")
        raw = await response.read()
    lines: list[tuple[float, str]] = []
    for line in _demux(raw).decode(errors="replace").splitlines():
        stamp, _, text = line.partition(" ")
        logged = datetime.fromisoformat(stamp).timestamp()
        if logged >= since:
            lines.append((logged, text))
    return lines


def _container_name(role: str) -> str:
    """Container of a role or compose service in this run."""
    # docker compose v2 names the first container of a service `<project>-<service>-1`
    return f"{os.environ[PROJECT_ENV]}-{role}-1"


def _demux(raw: bytes) -> bytes:
    """Join the payloads of docker's multiplexed log stream (8-byte header per frame)."""
    payload = bytearray()
    offset = 0
    while offset + 8 <= len(raw):
        size = int.from_bytes(raw[offset + 4 : offset + 8], "big")
        payload += raw[offset + 8 : offset + 8 + size]
        offset += 8 + size
    return bytes(payload)


async def _container_action(role: str, action: str) -> None:
    """POST a container action to the docker engine for a role's or service's container."""
    name = _container_name(role)
    timeout = aiohttp.ClientTimeout(total=DOCKER_TIMEOUT_S)
    async with (
        aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=DOCKER_SOCKET), timeout=timeout
        ) as session,
        session.post(f"http://localhost/containers/{name}/{action}") as response,
    ):
        # 304: the container already is in the wanted state
        if response.status >= 400:
            text = await response.text()
            raise AssertionError(f"docker {action} {name}: {response.status} {text}")
