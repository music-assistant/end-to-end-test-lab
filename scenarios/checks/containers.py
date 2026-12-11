"""Stop, start, restart, run commands in and read the log of a run's containers (docker API)."""

from __future__ import annotations

import math
import os
from datetime import datetime

import aiohttp

DOCKER_SOCKET = "/var/run/docker.sock"
# set on the tests container together with the socket mount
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


async def run_in(service: str, command: list[str]) -> str:
    """Run a command in a role's or service's container and return its output.

    Raises AssertionError when the command exits with an error.
    """
    name = _container_name(service)
    async with _docker() as session:
        create = {"Cmd": command, "AttachStdout": True, "AttachStderr": True, "Tty": True}
        async with session.post(
            f"http://localhost/containers/{name}/exec", json=create
        ) as response:
            if response.status >= 400:
                text = await response.text()
                raise AssertionError(f"docker exec in {name}: {response.status} {text}")
            exec_id = (await response.json())["Id"]
        # with a terminal the output is one raw stream, which ends when the command exits
        start = {"Detach": False, "Tty": True}
        async with session.post(f"http://localhost/exec/{exec_id}/start", json=start) as response:
            output = (await response.read()).decode(errors="replace")
        async with session.get(f"http://localhost/exec/{exec_id}/json") as response:
            exit_code = (await response.json())["ExitCode"]
    if exit_code != 0:
        raise AssertionError(f"{command[0]} in {name} exited with {exit_code}: {output}")
    return output


async def role_log(role: str, since: float) -> list[tuple[float, str]]:
    """Return the container's log lines from `since` on, each with docker's epoch timestamp."""
    name = _container_name(role)
    params = {"stdout": "1", "stderr": "1", "timestamps": "1", "since": str(math.floor(since))}
    async with (
        _docker() as session,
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


async def _container_action(role: str, action: str) -> None:
    """POST a container action to the docker engine for a role's or service's container."""
    name = _container_name(role)
    async with (
        _docker() as session,
        session.post(f"http://localhost/containers/{name}/{action}") as response,
    ):
        # 304: the container already is in the wanted state
        if response.status >= 400:
            text = await response.text()
            raise AssertionError(f"docker {action} {name}: {response.status} {text}")


def _container_name(service: str) -> str:
    """Return the container of a role or compose service of this run."""
    # docker compose v2 names the first container of a service `<project>-<service>-1`
    return f"{os.environ[PROJECT_ENV]}-{service}-1"


def _docker() -> aiohttp.ClientSession:
    """Return a session to the docker engine API."""
    timeout = aiohttp.ClientTimeout(total=DOCKER_TIMEOUT_S)
    return aiohttp.ClientSession(
        connector=aiohttp.UnixConnector(path=DOCKER_SOCKET), timeout=timeout
    )


def _demux(raw: bytes) -> bytes:
    """Join the payloads of docker's multiplexed log stream (8-byte header per frame)."""
    payload = bytearray()
    offset = 0
    while offset + 8 <= len(raw):
        size = int.from_bytes(raw[offset + 4 : offset + 8], "big")
        payload += raw[offset + 8 : offset + 8 + size]
        offset += 8 + size
    return bytes(payload)
