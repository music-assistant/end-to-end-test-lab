"""Config loader test."""

from pathlib import Path

import pytest

from labctl.config import (
    FRONTEND_UPSTREAM,
    REPO_ROOT,
    AudioInput,
    BenchConfig,
    HardwareConfig,
    PowerConfig,
    load_config,
    register_account,
    unregister_account,
)
from labctl.devices import Device


def test_example_config_loads() -> None:
    """The tracked example config is a valid LabConfig."""
    cfg = load_config(REPO_ROOT / "config" / "lab.example.toml")
    assert cfg.root == Path("/srv/lab")
    assert cfg.broker.capacity == 2
    assert cfg.runs_dir == Path("/srv/lab/runs")
    assert "nightly" in cfg.images
    assert sorted(cfg.devices) == [
        "appletv-1",
        "homepod-1",
        "homepods-1",
        "hometheater-1",
        "nestmini-1",
        "sonos-1",
        "wiim-1",
    ]
    assert cfg.devices["sonos-1"].providers == ("sonos",)
    assert cfg.devices["wiim-1"].providers == ("wiim", "airplay", "dlna")
    assert cfg.hardware is not None
    assert cfg.hardware.network == "lab-hw"
    assert cfg.notify_url is None
    assert cfg.bench == BenchConfig(microphones=1, line_inputs=5, haos_slots=1)
    assert cfg.inputs == {
        "mic:1": AudioInput("plughw:CARD=UMC1820,DEV=0", 10, 1),
        "line:1": AudioInput("plughw:CARD=UMC1820,DEV=0", 10, 5),
    }
    assert cfg.soloist_canary_dir == Path("/srv/lab/soloist-canary")


def test_device_id_with_player_kind_rejected(tmp_path: Path) -> None:
    """A device id must not look like a virtual player role."""
    path = tmp_path / "lab.toml"
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    path.write_text(example.replace("sonos-1 =", "sendspin-1 ="))
    with pytest.raises(ValueError, match="sendspin-1"):
        load_config(path)


def test_register_account(tmp_path: Path) -> None:
    """Registered sets land in [accounts] and every other line of the file stays."""
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    path = tmp_path / "lab.toml"
    path.write_text(example)
    spotify, apple = (
        Path("/srv/lab/accounts/spotify-a/data"),
        Path("/srv/lab/accounts/apple-a/data"),
    )
    register_account(path, "spotify-a", spotify)
    register_account(path, "apple-a", apple)
    cfg = load_config(path)
    assert cfg.accounts == {"spotify-a": spotify, "apple-a": apple}
    assert cfg.app_vars_file == Path("/srv/lab/secrets/app_vars.json")
    added = [line for line in path.read_text().splitlines() if line not in example.splitlines()]
    assert added == [f'spotify-a = "{spotify}"', f'apple-a = "{apple}"']


def test_unregister_account(tmp_path: Path) -> None:
    """Unregistering drops only that set's line."""
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    path = tmp_path / "lab.toml"
    path.write_text(example)
    apple = Path("/srv/lab/accounts/apple-a/data")
    register_account(path, "spotify-a", Path("/srv/lab/accounts/spotify-a/data"))
    register_account(path, "apple-a", apple)
    unregister_account(path, "spotify-a")
    assert load_config(path).accounts == {"apple-a": apple}
    removed = [line for line in example.splitlines() if line not in path.read_text().splitlines()]
    assert removed == []


def test_notify_url(tmp_path: Path) -> None:
    """A filled-in webhook URL is the notify URL."""
    path = tmp_path / "lab.toml"
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    path.write_text(example.replace('webhook_url = ""', 'webhook_url = "http://hook.test/x"'))
    assert load_config(path).notify_url == "http://hook.test/x"


def test_frontend_upstream(tmp_path: Path) -> None:
    """The frontend comes from its GitHub repo unless [refs] names another; its mirror is fixed."""
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    assert load_config(REPO_ROOT / "config" / "lab.example.toml").frontend_upstream == (
        FRONTEND_UPSTREAM
    )
    path = tmp_path / "lab.toml"
    path.write_text(
        example.replace(
            f'frontend_upstream = "{FRONTEND_UPSTREAM}"', 'frontend_upstream = "/srv/fork.git"'
        )
    )
    assert load_config(path).frontend_upstream == "/srv/fork.git"
    lines = example.splitlines()
    path.write_text("\n".join(line for line in lines if not line.startswith("frontend_upstream")))
    config = load_config(path)
    assert config.frontend_upstream == FRONTEND_UPSTREAM
    assert config.frontend_mirror == Path("/srv/lab/frontend.git")


def test_session_address_overrides_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """In a session container, `LAB_HOST` is the address account set logins use."""
    monkeypatch.setenv("LAB_HOST", "10.50.0.103")
    assert load_config(REPO_ROOT / "config" / "lab.example.toml").host == "10.50.0.103"


def test_session_hardware(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """In a session container, the host's `LAB_HW_*` are the run network, over any [hardware]."""
    example = REPO_ROOT / "config" / "lab.example.toml"
    text = example.read_text()
    without = tmp_path / "lab.toml"
    without.write_text(text[: text.index("[hardware]")] + text[text.index("[bench]") :])
    assert load_config(without).hardware is None
    session = HardwareConfig(
        "lab-hw", "eth0", "10.50.0.0/24", "10.50.0.1", "10.50.0.136/29", "10.50.0.136"
    )
    for key, value in vars(session).items():
        monkeypatch.setenv(f"LAB_HW_{key.upper()}", value)
    assert load_config(example).hardware == session
    assert load_config(without).hardware == session


def test_power(tmp_path: Path) -> None:
    """A device lists its power sockets; that needs a [power] table and a list of ids."""
    path = tmp_path / "lab.toml"
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    assert load_config(REPO_ROOT / "config" / "lab.example.toml").power == PowerConfig()
    wiim = 'wiim-1 = { providers = ["wiim", "airplay", "dlna"], name = "Office WiiM" }'
    powered = wiim.replace(" }", ', power = ["4", "pair 2"] }')
    path.write_text(example.replace(wiim, powered))
    with pytest.raises(ValueError, match="'wiim-1' has power sockets but there is no \\[power\\]"):
        load_config(path)
    path.write_text(example.replace(wiim, powered) + "[power]\nboot_s = 60\n")
    cfg = load_config(path)
    assert cfg.power == PowerConfig(idle_off_min=30, boot_s=60)
    assert cfg.devices["wiim-1"].power == ("4", "pair 2")
    assert cfg.devices["sonos-1"].power == ()
    path.write_text(example.replace(wiim, powered.replace('["4", "pair 2"]', '"4"')) + "[power]\n")
    with pytest.raises(ValueError, match="power of device 'wiim-1' must be a list"):
        load_config(path)


def test_inputs(tmp_path: Path) -> None:
    """An input of [bench] names its ALSA capture device, that device's channels, and its own."""
    path = tmp_path / "lab.toml"
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    line = '"line:5" = { capture = "hw:CARD=Line,DEV=0" }\n'
    path.write_text(example.replace("[inputs]\n", f"[inputs]\n{line}"))
    assert load_config(path).inputs == {
        "line:5": AudioInput("hw:CARD=Line,DEV=0", 1, 1),
        "mic:1": AudioInput("plughw:CARD=UMC1820,DEV=0", 10, 1),
        "line:1": AudioInput("plughw:CARD=UMC1820,DEV=0", 10, 5),
    }


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        ('"mic:2" = { capture = "hw:1" }', "input 'mic:2' is no microphone or line input"),
        ('"line:0" = { capture = "hw:1" }', "input 'line:0' is no microphone or line input"),
        ('"audio" = { capture = "hw:1" }', "input 'audio' is no microphone or line input"),
        ('"haos:1" = { capture = "hw:1" }', "input 'haos:1' is no microphone or line input"),
        ('"line:2" = { channels = 2 }', "capture of input 'line:2' must name an ALSA capture"),
        ('"line:2" = { capture = "" }', "capture of input 'line:2' must name an ALSA capture"),
        ('"line:2" = { capture = "hw:1", channels = 0 }', "channels of input 'line:2' must be"),
        ('"line:2" = { capture = "hw:1", channels = "2" }', "channels of input 'line:2' must be"),
        ('"line:2" = { capture = "hw:1", channel = 2 }', "channel of input 'line:2' must be one"),
        ('"line:2" = { capture = "hw:1", channels = 2, channel = 0 }', "channel of input 'line:2'"),
        (
            '"line:2" = { capture = "plughw:CARD=UMC1820,DEV=0", channels = 6, channel = 2 }',
            "inputs 'line:2' and 'mic:1' on plughw:CARD=UMC1820,DEV=0 differ in its channel count",
        ),
        (
            '"line:2" = { capture = "plughw:CARD=UMC1820,DEV=0", channels = 10 }',
            "inputs 'line:2' and 'mic:1' share channel 1 of plughw:CARD=UMC1820,DEV=0",
        ),
    ],
)
def test_inputs_refused(tmp_path: Path, entry: str, error: str) -> None:
    """An input that is no mic or line input of [bench], or has no channel of its own, fails."""
    path = tmp_path / "lab.toml"
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    path.write_text(example.replace("[inputs]\n", f"[inputs]\n{entry}\n"))
    with pytest.raises(ValueError, match=error):
        load_config(path)


def test_device_input(tmp_path: Path) -> None:
    """A device names the input that hears it; a device without one has none."""
    cfg = load_config(_with_wiim(tmp_path, 'provider = "wiim", input = "line:5"'))
    assert cfg.devices["wiim-1"].input == "line:5"
    assert cfg.devices["homepods-1"].input == "mic:1"
    assert cfg.devices["sonos-1"].input == ""


def test_device_esphome(tmp_path: Path) -> None:
    """A device names the host of its ESPHome API; a device without one has none."""
    cfg = load_config(_with_wiim(tmp_path, 'provider = "wiim", esphome = "10.50.0.86"'))
    assert cfg.devices["wiim-1"].esphome == "10.50.0.86"
    assert cfg.devices["sonos-1"].esphome == ""


@pytest.mark.parametrize("host", ['""', '"10.50.0.86/24"', '"a b"', "86"])
def test_device_esphome_refused(tmp_path: Path, host: str) -> None:
    """An ESPHome host that is no host name or address fails to load, naming the device."""
    with pytest.raises(ValueError, match="esphome of device 'wiim-1' must be a host name"):
        load_config(_with_wiim(tmp_path, f'provider = "wiim", esphome = {host}'))


@pytest.mark.parametrize("name", ['"mic:2"', '"line:6"', '"audio"', '""', "1"])
def test_device_input_refused(tmp_path: Path, name: str) -> None:
    """An input that is no microphone or line input of [bench] fails to load, naming the device."""
    with pytest.raises(ValueError, match="input of device 'wiim-1' must be a microphone or line"):
        load_config(_with_wiim(tmp_path, f'provider = "wiim", input = {name}'))


@pytest.mark.parametrize(
    ("entry", "providers"),
    [
        ('provider = "wiim"', ("wiim",)),
        ('providers = ["wiim", "airplay"]', ("wiim", "airplay")),
        ('provider = "airplay", providers = ["wiim", "airplay"]', ("wiim", "airplay")),
    ],
)
def test_device_providers(tmp_path: Path, entry: str, providers: tuple[str, ...]) -> None:
    """`providers` lists a device's domains; `provider` alone or next to it names one of them."""
    cfg = load_config(_with_wiim(tmp_path, entry))
    assert cfg.devices["wiim-1"].providers == providers


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        ("providers = []", "must be a list of provider domains"),
        ('providers = "wiim"', "must be a list of provider domains"),
        ("power = []", "must be a list of provider domains"),
        ('providers = ["wiim", "wiim"]', "lists a provider twice"),
        ('provider = "dlna", providers = ["wiim", "airplay"]', "must be one of its providers"),
    ],
)
def test_device_providers_refused(tmp_path: Path, entry: str, error: str) -> None:
    """An entry without a valid provider list fails to load, naming the device."""
    with pytest.raises(ValueError, match=f"'wiim-1' {error}"):
        load_config(_with_wiim(tmp_path, entry))


def test_device_probe(tmp_path: Path) -> None:
    """`probe` is the ip:port a device answers on while it has power; a device may have none."""
    cfg = load_config(_with_wiim(tmp_path, 'provider = "wiim", probe = "192.0.2.10:1400"'))
    assert cfg.devices["wiim-1"].probe == "192.0.2.10:1400"
    assert cfg.devices["sonos-1"].probe == ""


@pytest.mark.parametrize(
    "probe",
    [
        '""',
        '"192.0.2.10"',
        '":1400"',
        '"192.0.2..10:1400"',
        '"192.0.2.300:1400"',
        '"192.0.2.10\\u0000:1400"',
        '" 192.0.2.10:1400"',
        '"http://192.0.2.10:1400"',
        '"speaker.example:1400"',
        '"192.0.2.10:0"',
        '"192.0.2.10:65536"',
        '"192.0.2.10:http"',
        '"192.0.2.10:+1400"',
        "1400",
    ],
)
def test_device_probe_refused(tmp_path: Path, probe: str) -> None:
    """A probe that is not an IP address and a port 1-65535 fails to load, naming the device."""
    with pytest.raises(ValueError, match="probe of device 'wiim-1' must be an ip:port address"):
        load_config(_with_wiim(tmp_path, f'provider = "wiim", probe = {probe}'))


def test_device_pairing(tmp_path: Path) -> None:
    """A device's pairing file is kept by its id; a device without one has none."""
    cfg = load_config(
        _with_wiim(tmp_path, 'provider = "wiim", pairing = "/srv/lab/secrets/w.json"')
    )
    assert cfg.pairings == {"wiim-1": Path("/srv/lab/secrets/w.json")}


@pytest.mark.parametrize("pairing", ['"w.json"', '""', "1"])
def test_device_pairing_refused(tmp_path: Path, pairing: str) -> None:
    """A pairing that is not an absolute path fails to load, naming the device."""
    with pytest.raises(ValueError, match="pairing of device 'wiim-1' must be an absolute path"):
        load_config(_with_wiim(tmp_path, f'provider = "wiim", pairing = {pairing}'))


def test_home_theater_set(tmp_path: Path) -> None:
    """A set lists its members and gets their device ids; the TV has a remote and a capture."""
    cfg = load_config(REPO_ROOT / "config" / "lab.example.toml")
    assert cfg.devices["hometheater-1"].members == ("appletv-1", "homepods-1")
    assert cfg.devices["homepods-1"].deviceids == ("02:00:00:00:00:02", "02:00:00:00:00:03")
    assert cfg.devices["hometheater-1"].deviceids == (
        "02:00:00:00:00:01",
        "02:00:00:00:00:02",
        "02:00:00:00:00:03",
    )
    assert cfg.devices["appletv-1"].capture == "hw:CARD=Capture,DEV=0"
    assert cfg.devices["sonos-1"] == Device(("sonos",), "Office Sonos")
    assert cfg.remotes == {"appletv-1": Path("/srv/lab/secrets/appletv-1-remote.json")}


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        ('members = ["sonos-1", "tv-9"]', "members of device 'wiim-1' must be other devices"),
        ('members = ["wiim-1"]', "members of device 'wiim-1' must be other devices"),
        ('members = ["hometheater-1"]', "members of device 'wiim-1' must be other devices"),
        ('members = "sonos-1"', "members of device 'wiim-1' must be other devices"),
        ('members = ["appletv-1"]', "set 'wiim-1' needs a TV and at least one speaker"),
        ('members = ["appletv-1", "appletv-1"]', "set 'wiim-1' needs a TV and at least one"),
        ('deviceids = "02:00:00:00:00:04"', "deviceids of device 'wiim-1' must be a list"),
        ('remote = "remote.json"', "remote of device 'wiim-1' must be an absolute path"),
        ('members = ["sonos-1", "homepods-1"]', "members of set 'wiim-1' need deviceids"),
        ('members = ["homepods-1", "appletv-1"]', "and its TV 'homepods-1' a remote"),
    ],
)
def test_home_theater_set_refused(tmp_path: Path, entry: str, error: str) -> None:
    """Members are two or more distinct devices, no sets, with device ids; the TV has a remote."""
    with pytest.raises(ValueError, match=error):
        load_config(_with_wiim(tmp_path, f'provider = "wiim", {entry}'))


def test_music_dir_follows_the_tone_sources(tmp_path: Path) -> None:
    """The tone library directory is named after the generator and manifest it comes from."""
    (tmp_path / "tones").mkdir()
    (tmp_path / "tones" / "generate.py").write_text("generator")
    manifest = tmp_path / "tones" / "manifest.json"
    manifest.write_text("{}")
    cfg = load_config(REPO_ROOT / "config" / "lab.example.toml")
    library = cfg.music_dir(tmp_path)
    assert library.parent == Path("/srv/lab/music")
    assert cfg.music_dir(tmp_path) == library
    manifest.write_text('{"tracks": []}')
    assert cfg.music_dir(tmp_path) != library


def _with_wiim(tmp_path: Path, entry: str) -> Path:
    """Write the example config with `wiim-1` given `entry` as its providers."""
    example = (REPO_ROOT / "config" / "lab.example.toml").read_text()
    wiim = 'wiim-1 = { providers = ["wiim", "airplay", "dlna"], name = "Office WiiM" }'
    path = tmp_path / "lab.toml"
    path.write_text(example.replace(wiim, f'wiim-1 = {{ {entry}, name = "Office WiiM" }}'))
    return path
