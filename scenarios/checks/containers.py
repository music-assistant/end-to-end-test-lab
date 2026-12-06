"""Stop, start, restart and run commands in a run's containers through the docker engine API."""

from __future__ import annotations

import os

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
