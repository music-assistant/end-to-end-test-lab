"""Load the lab configuration from config/lab.toml."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from labctl.devices import Device

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "lab.toml"
TONE_SOURCES = ("tones/generate.py", "tones/manifest.json")
# the media library is made of tones, so it follows their sources too
MEDIA_SOURCES = (*TONE_SOURCES, "tones/media.py", "tones/media.json", "labctl/media_library.py")
# virtual player kinds a run starts as `<kind>-<n>` roles
PLAYER_KINDS = ("sendspin", "airplay", "dlna", "slim", "snap", "mpd", "cast")
# the frontend `lab run --frontend` builds, unless [refs] frontend_upstream names another
FRONTEND_UPSTREAM = "https://github.com/music-assistant/frontend.git"


@dataclass(frozen=True)
class BrokerConfig:
    """Lease broker settings."""

    socket: Path
    state_file: Path
    capacity: int
    lease_ttl_s: float
    heartbeat_s: float
    keep_ttl_s: float = 14400


@dataclass(frozen=True)
class BenchConfig:
    """Numbered exclusive resources of the bench that sessions lease besides its devices."""

    microphones: int = 0
    line_inputs: int = 0
    haos_slots: int = 0


@dataclass(frozen=True)
class AudioInput:
    """Where a bench microphone or line input comes in: a `channel` of an ALSA capture device."""

    capture: str
    # the device's channel count
    channels: int = 1
    # the input's own channel of it, 1-based
    channel: int = 1


@dataclass(frozen=True)
class PowerConfig:
    """When labd switches the power sockets of bench devices, see labctl/power.py."""

    # a socket goes off once no lease needed it for this long
    idle_off_min: float = 30
    # a device counts as ready this long after its socket went on
    boot_s: float = 90


@dataclass(frozen=True)
class HardwareConfig:
    """The macvlan network device runs join, and the shim address that reaches it."""

    network: str
    parent: str
    subnet: str
    gateway: str
    ip_range: str
    shim: str


@dataclass(frozen=True)
class LabConfig:
    """Everything labctl needs to know about this lab installation."""

    root: Path
    broker: BrokerConfig
    mirror: Path
    upstream: str
    images: dict[str, str]
    accounts: dict[str, Path] = field(default_factory=dict)
    app_vars_file: Path | None = None
    host: str = "127.0.0.1"
    devices: dict[str, Device] = field(default_factory=dict)
    # pairing file of each device that has one, by device id, see labctl/pairing.py
    pairings: dict[str, Path] = field(default_factory=dict)
    # the lab's own remote pairing file of each TV that has one, see labctl/hometheater.py
    remotes: dict[str, Path] = field(default_factory=dict)
    hardware: HardwareConfig | None = None
    bench: BenchConfig = field(default_factory=BenchConfig)
    # what a device run records of each microphone and line input, by lease name (`mic:1`)
    inputs: dict[str, AudioInput] = field(default_factory=dict)
    power: PowerConfig = field(default_factory=PowerConfig)
    # webhook the lab POSTs its notifications to, as JSON with `title` and `message`
    notify_url: str | None = None
    # the frontend repo `lab run --frontend` builds from, see labctl/frontend.py
    frontend_upstream: str = FRONTEND_UPSTREAM

    @property
    def runs_dir(self) -> Path:
        """Directory holding one subdirectory per run id."""
        return self.root / "runs"

    @property
    def refs_dir(self) -> Path:
        """Directory holding one git worktree per checked out sha."""
        return self.root / "refs"

    @property
    def golden_dir(self) -> Path:
        """Seed data dirs copied into every run without an account set."""
        return self.root / "golden"

    @property
    def accounts_dir(self) -> Path:
        """One directory per account set: golden data dir, token, login instance."""
        return self.root / "accounts"

    def music_dir(self, src: Path) -> Path:
        """Tone library of the tone generator and manifest in the lab tree at `src`."""
        # one directory per version, so runs of an older checkout keep the library they expect
        return self.root / "music" / tones_version(src)

    def media_dir(self, src: Path) -> Path:
        """Media library, for the media servers, of the lab tree at `src`."""
        return self.root / "music" / f"media-{media_version(src)}"

    @property
    def cache_dir(self) -> Path:
        """Shared caches: uv wheels, cliairplay binaries, frontend builds."""
        return self.root / "cache"

    @property
    def frontend_mirror(self) -> Path:
        """Bare mirror of the frontend repo, for runs on a frontend ref."""
        return self.root / "frontend.git"

    @property
    def flakes_file(self) -> Path:
        """Flake ledger: one JSON line per rerun test of a gate run."""
        return self.root / "flakes.jsonl"

    @property
    def soloist_canary_dir(self) -> Path:
        """The Soloist canary's last seen build and its lock."""
        return self.root / "soloist-canary"


def config_path() -> Path:
    """Return the config file in use; `LAB_CONFIG` overrides the default location."""
    return Path(os.environ.get("LAB_CONFIG", DEFAULT_CONFIG))


def session_lease() -> str | None:
    """Return the lease of the session this lab runs in, from `LAB_SESSION`; None outside one."""
    return os.environ.get("LAB_SESSION") or None


def load_config(path: Path | None = None) -> LabConfig:
    """Read the TOML config from `path` or `config_path()`."""
    with (path or config_path()).open("rb") as fh:
        raw = tomllib.load(fh)
    broker = raw["broker"]
    secrets = raw.get("secrets", {})
    # a session container's own run network, which the host sets when it clones the session
    hardware = {**raw.get("hardware", {}), **_session_hardware()}
    bench = BenchConfig(**raw.get("bench", {}))
    power = raw.get("power", {})
    return LabConfig(
        root=Path(raw["vm"]["root"]),
        broker=BrokerConfig(
            socket=Path(broker["socket"]),
            state_file=Path(broker["state_file"]),
            capacity=int(broker["capacity"]),
            lease_ttl_s=float(broker["lease_ttl_s"]),
            heartbeat_s=float(broker["heartbeat_s"]),
            keep_ttl_s=float(broker.get("keep_ttl_s", BrokerConfig.keep_ttl_s)),
        ),
        mirror=Path(raw["refs"]["mirror"]),
        upstream=raw["refs"]["upstream"],
        images=dict(raw["images"]),
        accounts={name: Path(p) for name, p in raw.get("accounts", {}).items()},
        app_vars_file=Path(secrets["app_vars_file"]) if "app_vars_file" in secrets else None,
        # a session container's own address, which the host sets when it clones the session
        host=os.environ.get("LAB_HOST") or raw["vm"]["host"],
        devices=_devices(raw.get("devices", {}), "power" in raw, bench),
        pairings=_files(raw.get("devices", {}), "pairing"),
        remotes=_files(raw.get("devices", {}), "remote"),
        hardware=HardwareConfig(**hardware) if hardware else None,
        bench=bench,
        inputs=_inputs(raw.get("inputs", {}), bench),
        power=PowerConfig(
            idle_off_min=float(power.get("idle_off_min", PowerConfig.idle_off_min)),
            boot_s=float(power.get("boot_s", PowerConfig.boot_s)),
        ),
        notify_url=raw.get("notify", {}).get("webhook_url") or None,
        frontend_upstream=raw["refs"].get("frontend_upstream", FRONTEND_UPSTREAM),
    )


def tones_version(root: Path = REPO_ROOT) -> str:
    """Return the hash of the tone generator and manifest under `root` that names their library."""
    return _sources_version(root, TONE_SOURCES)


def media_version(root: Path = REPO_ROOT) -> str:
    """Return the hash of the media library's sources under `root` that names the library."""
    return _sources_version(root, MEDIA_SOURCES)


def register_account(config_file: Path, name: str, data_dir: Path) -> None:
    """Add `<name> = "<data_dir>"` at the end of the [accounts] table, keeping everything else."""
    lines = config_file.read_text().splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if line.strip() == "[accounts]"]
    if not headers:
        msg = f"no [accounts] table in {config_file}"
        raise RuntimeError(msg)
    end = headers[0] + 1
    for i in range(end, len(lines)):
        if lines[i].startswith("["):
            break
        if lines[i].strip():
            end = i + 1
    lines.insert(end, f'{name} = "{data_dir}"\n')
    config_file.write_text("".join(lines))


def unregister_account(config_file: Path, name: str) -> None:
    """Remove the `<name> = ...` line from the [accounts] table, keeping everything else."""
    lines = config_file.read_text().splitlines(keepends=True)
    in_accounts = False
    for i, line in enumerate(lines):
        if line.startswith("["):
            in_accounts = line.strip() == "[accounts]"
        elif in_accounts and line.split("=", 1)[0].strip() == name:
            del lines[i]
            config_file.write_text("".join(lines))
            return
    msg = f"no account {name} in {config_file}"
    raise RuntimeError(msg)


def _session_hardware() -> dict[str, str]:
    """Return the [hardware] values set as `LAB_HW_<KEY>` in the environment."""
    return {
        key.name: value
        for key in fields(HardwareConfig)
        if (value := os.environ.get(f"LAB_HW_{key.name.upper()}"))
    }


def _devices(
    raw: dict[str, dict[str, Any]], powered: bool, bench: BenchConfig
) -> dict[str, Device]:
    """Registry entries of the [devices] table.

    Ids must not look like virtual player roles. `providers` lists the provider domains that serve
    the device; `provider` alone is the one-provider form, and next to `providers` it must be one
    of them. `power` must be a list of socket ids, and needs a `[power]` table (`powered`).
    `probe` must be an `ip:port` address. `deviceids` must be a list of AirPlay device ids.
    `members` makes the entry a home theater set: two or more other devices of the table, each once,
    that are no sets and have `deviceids`, the first a TV with a `remote` pairing file. A set gets
    the `deviceids` of its members. `input` must be a microphone or line input of `bench`.
    `esphome` must be a host name or IPv4 address.
    """
    for device_id, entry in raw.items():
        if device_id.rsplit("-", 1)[0] in PLAYER_KINDS:
            msg = f"device id {device_id!r} uses a virtual player kind, pick another prefix"
            raise ValueError(msg)
        sockets = entry.get("power", [])
        if not isinstance(sockets, list) or not all(isinstance(s, str) and s for s in sockets):
            msg = f"power of device {device_id!r} must be a list of socket ids"
            raise ValueError(msg)
        if sockets and not powered:
            msg = f"device {device_id!r} has power sockets but there is no [power] table"
            raise ValueError(msg)
        deviceids = entry.get("deviceids", [])
        if not isinstance(deviceids, list) or not all(isinstance(d, str) and d for d in deviceids):
            msg = f"deviceids of device {device_id!r} must be a list of AirPlay device ids"
            raise ValueError(msg)
        members = entry.get("members", [])
        if not isinstance(members, list) or not all(
            isinstance(m, str) and m in raw and m != device_id and "members" not in raw[m]
            for m in members
        ):
            msg = f"members of device {device_id!r} must be other devices of the table, no sets"
            raise ValueError(msg)
        if len(members) == 1 or len(set(members)) != len(members):
            msg = f"set {device_id!r} needs a TV and at least one speaker device, each listed once"
            raise ValueError(msg)
        if members and not (
            all(raw[m].get("deviceids") for m in members) and "remote" in raw[members[0]]
        ):
            msg = f"members of set {device_id!r} need deviceids, and its TV {members[0]!r} a remote"
            raise ValueError(msg)
        if "input" in entry and not _is_input(entry["input"], bench):
            msg = f"input of device {device_id!r} must be a microphone or line input of [bench]"
            raise ValueError(msg)
        host = entry.get("esphome")
        if host is not None and not (isinstance(host, str) and re.fullmatch(r"[\w.-]+", host)):
            msg = f"esphome of device {device_id!r} must be a host name or IPv4 address"
            raise ValueError(msg)
    # entries may carry more keys than the ones a Device needs
    return {
        device_id: Device(
            _providers(device_id, entry),
            entry["name"],
            tuple(entry.get("power", ())),
            _probe(device_id, entry),
            tuple(entry.get("members", ())),
            _deviceids(raw, entry),
            entry.get("capture", ""),
            entry.get("input", ""),
            entry.get("esphome", ""),
        )
        for device_id, entry in raw.items()
    }


def _inputs(raw: dict[str, dict[str, Any]], bench: BenchConfig) -> dict[str, AudioInput]:
    """Entries of the [inputs] table.

    Keys must be lease names of the bench's microphones and line inputs, `mic:<n>` and `line:<n>`.
    `capture` must name an ALSA capture device, `channels` must be a positive integer, the same for
    every input on that device, and `channel` one of them that no other input on it takes.
    """
    inputs: dict[str, AudioInput] = {}
    for name, entry in raw.items():
        if not _is_input(name, bench):
            msg = f"input {name!r} is no microphone or line input of [bench]"
            raise ValueError(msg)
        capture = entry.get("capture")
        channels = entry.get("channels", AudioInput.channels)
        channel = entry.get("channel", AudioInput.channel)
        if not (isinstance(capture, str) and capture):
            msg = f"capture of input {name!r} must name an ALSA capture device"
            raise ValueError(msg)
        if not (isinstance(channels, int) and channels > 0):
            msg = f"channels of input {name!r} must be a positive integer"
            raise ValueError(msg)
        if not (isinstance(channel, int) and 0 < channel <= channels):
            msg = f"channel of input {name!r} must be one of its {channels} channels"
            raise ValueError(msg)
        for other, known in inputs.items():
            if known.capture == capture and known.channels != channels:
                msg = f"inputs {other!r} and {name!r} on {capture} differ in its channel count"
                raise ValueError(msg)
            if known.capture == capture and known.channel == channel:
                msg = f"inputs {other!r} and {name!r} share channel {channel} of {capture}"
                raise ValueError(msg)
        inputs[name] = AudioInput(capture, channels, channel)
    return inputs


def _is_input(name: object, bench: BenchConfig) -> bool:
    """Return whether `name` is the lease name of a microphone or line input of `bench`."""
    if not isinstance(name, str):
        return False
    kind, _, number = name.partition(":")
    counts = {"mic": bench.microphones, "line": bench.line_inputs}
    return number.isdecimal() and 0 < int(number) <= counts.get(kind, 0)


def _providers(device_id: str, entry: dict[str, Any]) -> tuple[str, ...]:
    """Return the provider domains of a [devices] entry."""
    # labd and checkouts that only know `provider` read the same file, so an entry may carry both
    listed = entry.get("providers", [entry.get("provider")])
    valid = isinstance(listed, list) and all(isinstance(p, str) and p for p in listed)
    if not valid or not listed:
        msg = f"providers of device {device_id!r} must be a list of provider domains"
        raise ValueError(msg)
    if len(set(listed)) != len(listed):
        msg = f"device {device_id!r} lists a provider twice"
        raise ValueError(msg)
    if entry.get("provider", listed[0]) not in listed:
        msg = f"provider of device {device_id!r} must be one of its providers"
        raise ValueError(msg)
    return tuple(listed)


def _deviceids(raw: dict[str, dict[str, Any]], entry: dict[str, Any]) -> tuple[str, ...]:
    """Return the AirPlay device ids of a [devices] entry, those of its members for a set."""
    if members := entry.get("members"):
        return tuple(d for member in members for d in raw[member]["deviceids"])
    return tuple(entry.get("deviceids", ()))


def _probe(device_id: str, entry: dict[str, Any]) -> str:
    """Return the probe address of a [devices] entry, empty for none."""
    probe = entry.get("probe")
    if probe is None:
        return ""
    host, _, port = str(probe).rpartition(":")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        host = ""
    if not (isinstance(probe, str) and host and port.isdecimal() and 0 < int(port) < 65536):
        msg = f"probe of device {device_id!r} must be an ip:port address"
        raise ValueError(msg)
    return probe


def _files(raw: dict[str, dict[str, Any]], key: str) -> dict[str, Path]:
    """Return the file each [devices] entry that names one under `key` names, by device id."""
    for device_id, entry in raw.items():
        path = entry.get(key)
        if path is not None and not (isinstance(path, str) and Path(path).is_absolute()):
            msg = f"{key} of device {device_id!r} must be an absolute path"
            raise ValueError(msg)
    return {device_id: Path(entry[key]) for device_id, entry in raw.items() if key in entry}


def _sources_version(root: Path, sources: tuple[str, ...]) -> str:
    """Return the hash of the content of `sources` under `root`."""
    digest = hashlib.sha256(b"".join((root / source).read_bytes() for source in sources))
    return digest.hexdigest()[:16]
