#!/usr/bin/env python3
"""Onboard a fresh HAOS and install the Music Assistant dev app; print a long-lived access token.

Usage: setup-haos.py <address> <password file> [<ESPHome device> <its key file>] ...
       setup-haos.py --update <address> <token file>

The owner user is `lab`, with the password in the file. The dev app is installed but not started,
and starts only when asked, so each clone of this HAOS starts it on a fresh data dir. Each ESPHome
device, by address or hostname, is added as a discovered one is, with the encryption key it has
from the key file, which every clone shares. make-haos-template.sh runs this on the bench host,
which needs python3-websocket.

With --update, it installs the updates Supervisor offers for itself, Home Assistant Core, HAOS and
the dev app on an onboarded HAOS, as the owner with the token in the file, logs each one, and
prints `<part> <version>` for each part once done: refresh-haos-template.sh runs it on a clone of
the template and compares that with what the template was made with, so an update Supervisor made
of itself as it started counts too.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import websocket

APP_REPOSITORY = "https://github.com/music-assistant/home-assistant-addon"
# the dev app's slug: Supervisor prefixes it with a hash of its repository's URL
APP = "d5369777_music_assistant_dev"
USER = "lab"
# the first boot downloads Home Assistant Core before it answers
BOOT_TIMEOUT_S = 1800.0
TOKEN_DAYS = 3650
ESPHOME_PORT = 6053
# each update, with Core's restart or HAOS's reboot that it brings, and the dev app's image build
UPDATE_TIMEOUT_S = 1800.0
# an update call that takes longer goes on in Supervisor, which the version then tells
CALL_TIMEOUT_S = 120.0
POLL_S = 10.0
# what --update brings up to date, in Supervisor's order: Core and HAOS need a current Supervisor;
# Core's and the app's update go on in Supervisor's background, the others return when done, and
# HAOS's runs after a reboot
IN_BACKGROUND = {"backup": False, "background": True}
PARTS = (
    ("Supervisor", "/supervisor/info", "/supervisor/update", None),
    ("Home Assistant Core", "/core/info", "/core/update", IN_BACKGROUND),
    ("HAOS", "/os/info", "/os/update", None),
    (APP, f"/addons/{APP}/info", f"/store/addons/{APP}/update", IN_BACKGROUND),
)


class HomeAssistant:
    """Home Assistant's WebSocket API, logged in with an access token."""

    def __init__(self, url: str, access_token: str, timeout: float | None = None) -> None:
        """Connect to the Home Assistant at `url` and log in; `timeout` bounds each reply."""
        self._ws = websocket.create_connection(
            f"ws://{url.removeprefix('http://')}/api/websocket", timeout=timeout
        )
        self._id = 0
        self._recv()
        self._ws.send(json.dumps({"type": "auth", "access_token": access_token}))
        if (reply := self._recv())["type"] != "auth_ok":
            msg = f"WebSocket login failed: {reply}"
            raise SystemExit(msg)

    def call(self, message: dict[str, Any]) -> Any:
        """Send a command and return its result."""
        self._id += 1
        self._ws.send(json.dumps({"id": self._id, **message}))
        while (reply := self._recv()).get("id") != self._id:
            pass
        if not reply["success"]:
            msg = f"{message['type']} {message.get('endpoint', '')} failed: {reply['error']}"
            raise SystemExit(msg)
        return reply["result"]

    def supervisor(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        timeout: float | None = 60,
    ) -> Any:
        """Call the Supervisor API; `timeout` None waits as long as it takes."""
        message: dict[str, Any] = {
            "type": "supervisor/api",
            "endpoint": endpoint,
            "method": method,
            "timeout": timeout,
        }
        return self.call(message if data is None else {**message, "data": data})

    def close(self) -> None:
        """Close the connection."""
        self._ws.close()

    def _recv(self) -> Any:
        """Return the next message; Home Assistant closing the connection, as it restarts, fails."""
        if not (data := self._ws.recv()):
            msg = "Home Assistant closed the connection"
            raise websocket.WebSocketConnectionClosedException(msg)
        return json.loads(data)


def main() -> None:
    """Set up the HAOS at the address given and print its token, or update it with --update."""
    if sys.argv[1:2] == ["--update"]:
        address, token_file = sys.argv[2:]
        update(f"http://{address}", Path(token_file).read_text().strip())
        return
    address, password_file, *esphome = sys.argv[1:]
    pairs = zip(esphome[::2], esphome[1::2], strict=True)
    keys = {host: Path(file).read_text().strip() for host, file in pairs}
    # under Supervisor, Home Assistant serves on port 80; a fresh one also redirects port 8123
    # there until it is onboarded
    url = f"http://{address}"
    password = Path(password_file).read_text().strip()
    _wait_for_onboarding(url)
    ha = HomeAssistant(url, _onboard(url, password))
    try:
        token = ha.call(
            {"type": "auth/long_lived_access_token", "client_name": "lab", "lifespan": TOKEN_DAYS}
        )
        # Supervisor has it built in, these days
        repositories = ha.supervisor("get", "/store/repositories")
        if APP_REPOSITORY not in {repository["source"] for repository in repositories}:
            ha.supervisor("post", "/store/repositories", {"repository": APP_REPOSITORY})
        _log(f"installing {APP}")
        # Supervisor builds the app's image, which takes minutes
        ha.supervisor("post", f"/store/addons/{APP}/install", timeout=None)
        ha.supervisor("post", f"/addons/{APP}/options", {"boot": "manual"})
        info = ha.supervisor("get", f"/addons/{APP}/info")
        _log(f"{APP} {info['version']} installed, {info['state']}")
    finally:
        ha.close()
    for host, key in keys.items():
        _add_esphome(url, token, host, key)
    print(token)


def update(url: str, access_token: str) -> None:
    """Install every update Supervisor offers, in PARTS' order; print each part's version after."""
    _reload(url, access_token)
    versions = []
    for name, info_endpoint, update_endpoint, data in PARTS:
        ha, info = _running(url, access_token, info_endpoint)
        new = info["version_latest"] if info.get("update_available") else None
        try:
            if new is not None:
                _log(f"updating {name} {_version(name, info)} to {new}")
                try:
                    ha.supervisor("post", update_endpoint, data, timeout=None)
                except (OSError, websocket.WebSocketException, SystemExit) as err:
                    # Supervisor restarts under the call, which it shields, and a call past
                    # CALL_TIMEOUT_S goes on there: the version tells how it went
                    _log(f"the update call ended with {err!r}")
        finally:
            ha.close()
        if new is not None:
            if name == "HAOS":
                _reboot_into(url, access_token, new)
            ha, info = _running(url, access_token, info_endpoint, _runs(name, new))
            ha.close()
        _log(f"{name} {_version(name, info)}")
        versions.append(f"{name} {_version(name, info)}")
    print("\n".join(versions), flush=True)


def _version(name: str, info: dict[str, Any]) -> str:
    """Return the version of a part that runs: HAOS's is its booted slot's, not one to boot into."""
    if name == "HAOS":
        slot = info.get("boot_slots", {}).get(info.get("boot"), {})
        if slot.get("version"):
            return str(slot["version"])
    return str(info["version"])


def _runs(name: str, version: str) -> Callable[[dict[str, Any]], bool]:
    """Return whether a part's info says it runs `version`."""
    return lambda info: _version(name, info) == version


def _reboot_into(url: str, access_token: str, version: str) -> None:
    """Reboot HAOS into `version` once Supervisor has installed it in the other boot slot."""

    def installed(info: dict[str, Any]) -> bool:
        return version in (info.get("version_pending"), _version("HAOS", info))

    ha, info = _running(url, access_token, "/os/info", installed)
    try:
        if _version("HAOS", info) != version:
            _log(f"rebooting into HAOS {version}")
            ha.supervisor("post", "/host/reboot", timeout=CALL_TIMEOUT_S)
    except (OSError, websocket.WebSocketException, SystemExit) as err:
        # the reboot takes the connection with it
        _log(f"the reboot call ended with {err!r}")
    finally:
        ha.close()


def _reload(url: str, access_token: str) -> None:
    """Have Supervisor fetch what it knows of new versions, and the app repository's.

    The fetch can start Supervisor's own update, which restarts it under the next call.
    """
    deadline = time.monotonic() + UPDATE_TIMEOUT_S
    while True:
        ha, _ = _running(url, access_token)
        try:
            ha.supervisor("post", "/reload_updates", timeout=CALL_TIMEOUT_S)
            ha.supervisor("post", "/store/reload", timeout=CALL_TIMEOUT_S)
            return
        except (OSError, websocket.WebSocketException, SystemExit) as err:
            if time.monotonic() > deadline:
                msg = f"Supervisor did not reload its updates within {UPDATE_TIMEOUT_S:.0f} s"
                raise SystemExit(msg) from err
        finally:
            ha.close()
        time.sleep(POLL_S)


def _running(
    url: str,
    access_token: str,
    info_endpoint: str = "/info",
    done: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[HomeAssistant, dict[str, Any]]:
    """Wait until Supervisor runs and `info_endpoint` answers, with an answer `done` takes if given.

    Return a fresh connection and the answer. Core answers before its Supervisor integration is
    up, and Supervisor refuses updates while it starts up; Supervisor restarts, Core restarts and
    HAOS reboots on the way.
    """
    deadline = time.monotonic() + UPDATE_TIMEOUT_S
    while True:
        ha = _connected(url, access_token, deadline)
        try:
            if ha.supervisor("get", "/info").get("state", "running") == "running":
                info: dict[str, Any] = ha.supervisor("get", info_endpoint)
                if done is None or done(info):
                    return ha, info
        except (OSError, websocket.WebSocketException, SystemExit):
            pass
        ha.close()
        if time.monotonic() > deadline:
            msg = f"{info_endpoint} did not answer as it should within {UPDATE_TIMEOUT_S:.0f} s"
            raise SystemExit(msg)
        time.sleep(POLL_S)


def _connected(url: str, access_token: str, deadline: float) -> HomeAssistant:
    """Log in to Home Assistant once it answers, by `deadline`."""
    while True:
        try:
            return HomeAssistant(url, access_token, CALL_TIMEOUT_S)
        except (OSError, websocket.WebSocketException) as err:
            if time.monotonic() > deadline:
                msg = f"Home Assistant at {url} did not answer: {err!r}"
                raise SystemExit(msg) from err
            time.sleep(POLL_S)


def _wait_for_onboarding(url: str) -> None:
    """Wait until Home Assistant Core answers with its onboarding steps, none of them done."""
    deadline = time.monotonic() + BOOT_TIMEOUT_S
    while True:
        try:
            steps = _request(f"{url}/api/onboarding")
        except (OSError, ValueError):
            # not up yet, or the landing page
            steps = None
        if isinstance(steps, list):
            if any(step["done"] for step in steps):
                msg = "this Home Assistant is onboarded already"
                raise SystemExit(msg)
            return
        if time.monotonic() > deadline:
            msg = f"Home Assistant did not come up within {BOOT_TIMEOUT_S:.0f} s"
            raise SystemExit(msg)
        time.sleep(10)


def _onboard(url: str, password: str) -> str:
    """Create the owner and finish onboarding; return the owner's access token."""
    client_id = f"{url}/"
    user = {
        "client_id": client_id,
        "name": USER,
        "username": USER,
        "password": password,
        "language": "en",
    }
    code = _request(f"{url}/api/onboarding/users", user)["auth_code"]
    grant = {"grant_type": "authorization_code", "code": code, "client_id": client_id}
    access_token: str = _request(f"{url}/auth/token", form=grant)["access_token"]
    for step in ("core_config", "analytics"):
        _request(f"{url}/api/onboarding/{step}", {}, access_token)
    redirect = {"client_id": client_id, "redirect_uri": f"{url}/?auth_callback=1"}
    _request(f"{url}/api/onboarding/integration", redirect, access_token)
    _log(f"onboarded, owner {USER}")
    return access_token


def _add_esphome(url: str, token: str, host: str, key: str) -> None:
    """Add the ESPHome device at `host`, with its encryption key."""
    flow = f"{url}/api/config/config_entries/flow"
    flow_id = _request(flow, {"handler": "esphome"}, token)["flow_id"]
    result = _request(f"{flow}/{flow_id}", {"host": host, "port": ESPHOME_PORT}, token)
    if result.get("step_id") == "encryption_key":
        result = _request(f"{flow}/{flow_id}", {"noise_psk": key}, token)
    if result["type"] != "create_entry":
        step = result.get("step_id") or result.get("reason")
        _log(f"warning: ESPHome device {host} not added, Home Assistant is at {step}")
        return
    _log(f"ESPHome device {result['title']} added")


def _request(
    url: str,
    body: dict[str, Any] | None = None,
    token: str | None = None,
    form: dict[str, str] | None = None,
) -> Any:
    """Send a GET, or a POST with a JSON `body` or a `form`, and return the JSON reply."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=30) as reply:
        # Home Assistant does not redirect; the landing page that shows while Core downloads does
        if reply.url != url:
            msg = f"{url} redirects to {reply.url}"
            raise ValueError(msg)
        return json.loads(reply.read())


def _log(message: str) -> None:
    """Print progress on stderr: stdout carries only the token."""
    print(message, file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
