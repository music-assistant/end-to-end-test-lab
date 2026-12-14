"""Stored pairings of bench devices, which a run hands its fresh server before it boots.

A pairing file is JSON in the server's own terms: `server_id`, the server id the device was paired
under, and `setup_data`, what the server stores per protocol id under
`player_protocols/<protocol id>/setup_data` in `settings.json`. It holds credentials, so errors
name the file and its keys, never a value.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KEYS = {"server_id", "setup_data"}
# the shape of the server ids the server makes itself, uuid4 hex
SERVER_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Pairing:
    """The server id devices were paired under and the setup data of their protocols."""

    server_id: str
    # by protocol id; it holds credentials, so a printed pairing leaves it out
    setup_data: dict[str, dict[str, Any]] = field(repr=False)


def load(path: Path) -> Pairing:
    """Read a pairing file; a ValueError names the file and what is wrong in it."""
    try:
        raw = json.loads(path.read_text())
    except json.JSONDecodeError as err:
        msg = f"pairing file {path} is no valid JSON: line {err.lineno} column {err.colno}"
        raise ValueError(msg) from err
    if not isinstance(raw, dict):
        msg = f"pairing file {path} must hold a JSON object"
        raise ValueError(msg)
    if set(raw) != KEYS:
        msg = f"pairing file {path} has the keys {sorted(raw)}, it needs {sorted(KEYS)}"
        raise ValueError(msg)
    if not isinstance(raw["server_id"], str) or not SERVER_ID.fullmatch(raw["server_id"]):
        msg = f"server_id in pairing file {path} must be 32 lowercase hex characters"
        raise ValueError(msg)
    setup_data = raw["setup_data"]
    valid = isinstance(setup_data, dict) and all(
        isinstance(values, dict) and values for values in setup_data.values()
    )
    if not valid or not setup_data:
        msg = f"setup_data in pairing file {path} must map protocol ids to non-empty objects"
        raise ValueError(msg)
    return Pairing(raw["server_id"], setup_data)


def of_devices(files: Mapping[str, Path], devices: Iterable[str]) -> Pairing | None:
    """Return the pairing a run of `devices` hands its server, None when none of them has one.

    `files` holds the pairing file of each paired device by device id. The setup data of the paired
    devices is merged; devices paired under different server ids cannot share a run and raise a
    ValueError.
    """
    pairings = {device: load(files[device]) for device in devices if device in files}
    server_ids = {pairing.server_id for pairing in pairings.values()}
    if len(server_ids) > 1:
        names = ", ".join(sorted(pairings))
        msg = f"devices {names} were paired under different server ids and cannot share a run"
        raise ValueError(msg)
    if not pairings:
        return None
    setup_data = {
        protocol_id: values
        for pairing in pairings.values()
        for protocol_id, values in pairing.setup_data.items()
    }
    return Pairing(server_ids.pop(), setup_data)
