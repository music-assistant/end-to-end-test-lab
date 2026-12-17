"""The dev app's data dir on a session's HAOS, built from goldens, and credentials written back."""

import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

from labctl import haos_data
from labctl.config import BrokerConfig, LabConfig
from labctl.pairing import Pairing

SERVER_ID = "0" * 32


def _encrypt(key: str, plain: str) -> str:
    return haos_data.ENCRYPTED + Fernet(key.encode()).encrypt(plain.encode()).decode()


def _decrypt(key: str, value: str) -> str:
    token = value.removeprefix(haos_data.ENCRYPTED).encode()
    return Fernet(key.encode()).decrypt(token).decode()


def _golden(
    data_dir: Path, providers: dict[str, Any], key: str | None, server_id: str = SERVER_ID
) -> None:
    """Write a golden data dir with these providers, an auth db and logs the app needs not."""
    data_dir.mkdir(parents=True)
    settings: dict[str, Any] = {
        "server_id": server_id,
        "onboard_done": True,
        "providers": providers,
    }
    if key is not None:
        settings[haos_data.ENCRYPTION_KEY] = key
    (data_dir / "settings.json").write_text(json.dumps(settings))
    (data_dir / "auth.db").write_bytes(b"auth")
    (data_dir / "musicassistant.log").write_text("log")
    (data_dir / "library.db.backup").write_bytes(b"old")
    (data_dir.parent / "token").write_text("set-token\n")


def _provider(domain: str, instance_id: str, setup_data: dict[str, Any]) -> dict[str, Any]:
    return {"domain": domain, "instance_id": instance_id, "values": {}, "setup_data": setup_data}


@pytest.fixture
def keys() -> dict[str, str]:
    """Return an encryption key per account set."""
    return {"spotify-a": Fernet.generate_key().decode(), "tidal-a": Fernet.generate_key().decode()}


@pytest.fixture
def config(tmp_path: Path, keys: dict[str, str]) -> LabConfig:
    """Return a lab with the golden of runs without a set and two account sets."""
    golden = tmp_path / "golden" / "tier1"
    golden.mkdir(parents=True)
    (golden / "settings.json").write_text(json.dumps({"server_id": SERVER_ID, "providers": {}}))
    (golden / "auth.db").write_bytes(b"auth")
    (golden / "token").write_text("lab-token\n")
    spotify = tmp_path / "accounts" / "spotify-a" / "data"
    spotify_setup = {
        "refresh_token_global": _encrypt(keys["spotify-a"], "spotify-refresh"),
        "audiobooks_supported": False,
    }
    _golden(
        spotify,
        {
            "spotify--a": _provider("spotify", "spotify--a", spotify_setup),
            "mcp_server": _provider("mcp_server", "mcp_server", {}),
        },
        keys["spotify-a"],
        server_id="1" * 32,
    )
    (spotify / "spotify").mkdir()
    (spotify / "spotify" / "credentials").write_text("librespot")
    tidal = tmp_path / "accounts" / "tidal-a" / "data"
    tidal_setup = {
        "auth_token": _encrypt(keys["tidal-a"], "tidal-auth"),
        "refresh_token": _encrypt(keys["tidal-a"], "tidal-refresh"),
        "expiry_time": 1.0,
    }
    _golden(tidal, {"tidal--t": _provider("tidal", "tidal--t", tidal_setup)}, keys["tidal-a"])
    broker = BrokerConfig(tmp_path / "sock", tmp_path / "state.json", 1, 120, 30)
    accounts = {"spotify-a": spotify, "tidal-a": tidal}
    return LabConfig(tmp_path, broker, tmp_path / "server.git", "upstream", {}, accounts)


def _settings(data_dir: Path) -> dict[str, Any]:
    settings: dict[str, Any] = json.loads((data_dir / "settings.json").read_text())
    return settings


def test_without_sets_from_the_runs_golden(config: LabConfig, tmp_path: Path) -> None:
    """Without account sets the app gets the golden of runs, under a new server id."""
    data = tmp_path / "data"
    data.mkdir()
    seeded = haos_data.build(config, data)
    assert seeded.token == "lab-token"
    assert seeded.account_sets == ()
    assert (data / "auth.db").read_bytes() == b"auth"
    assert _settings(data)["server_id"] not in (SERVER_ID, "")


def test_without_a_golden(config: LabConfig, tmp_path: Path) -> None:
    """A lab whose runs have not built their golden yet says so."""
    (config.golden_dir / "tier1" / "token").unlink()
    with pytest.raises(ValueError, match="a run without an account set builds it"):
        haos_data.build(config, tmp_path)


def test_one_set_is_its_golden(config: LabConfig, tmp_path: Path, keys: dict[str, str]) -> None:
    """One set gives its golden as it is, without logs and backups, under its server id."""
    data = tmp_path / "data"
    data.mkdir()
    seeded = haos_data.build(config, data, ["spotify-a"])
    assert seeded.token == "set-token"
    assert seeded.providers == {"spotify-a": ["spotify--a"]}
    settings = _settings(data)
    assert settings["server_id"] == "1" * 32
    assert settings[haos_data.ENCRYPTION_KEY] == keys["spotify-a"]
    assert (data / "spotify" / "credentials").read_text() == "librespot"
    assert not (data / "musicassistant.log").exists()
    assert not (data / "library.db.backup").exists()


def test_a_second_set_is_encrypted_with_the_first_sets_key(
    config: LabConfig, tmp_path: Path, keys: dict[str, str]
) -> None:
    """The second set's credentials come along, readable with the first set's key."""
    data = tmp_path / "data"
    data.mkdir()
    seeded = haos_data.build(config, data, ["spotify-a", "tidal-a"])
    assert seeded.providers == {"spotify-a": ["spotify--a"], "tidal-a": ["tidal--t"]}
    tidal = _settings(data)["providers"]["tidal--t"]["setup_data"]
    assert _decrypt(keys["spotify-a"], tidal["auth_token"]) == "tidal-auth"
    assert _decrypt(keys["spotify-a"], tidal["refresh_token"]) == "tidal-refresh"
    assert tidal["expiry_time"] == 1.0
    # the golden itself is untouched
    golden = _settings(config.accounts["tidal-a"])["providers"]["tidal--t"]["setup_data"]
    assert _decrypt(keys["tidal-a"], golden["auth_token"]) == "tidal-auth"


def test_a_set_without_a_key_cannot_be_merged(config: LabConfig, tmp_path: Path) -> None:
    """A set from before the server's own encryption key fails with what to do about it."""
    path = config.accounts["tidal-a"] / "settings.json"
    settings = json.loads(path.read_text())
    del settings[haos_data.ENCRYPTION_KEY]
    path.write_text(json.dumps(settings))
    with pytest.raises(ValueError, match="open and freeze the set again"):
        haos_data.build(config, tmp_path, ["spotify-a", "tidal-a"])


def test_a_first_set_without_a_key_fails_before_the_app_runs(
    config: LabConfig, tmp_path: Path
) -> None:
    """A single set without its key fails at build, before the app could renew a credential."""
    path = config.accounts["tidal-a"] / "settings.json"
    settings = json.loads(path.read_text())
    del settings[haos_data.ENCRYPTION_KEY]
    path.write_text(json.dumps(settings))
    data = tmp_path / "data"
    data.mkdir()
    with pytest.raises(ValueError, match="open and freeze the set again"):
        haos_data.build(config, data, ["tidal-a"])


def test_a_set_named_twice_is_one_set(config: LabConfig, tmp_path: Path) -> None:
    """A set named twice keeps its providers, so `down` writes its credentials back."""
    data = tmp_path / "data"
    data.mkdir()
    seeded = haos_data.build(config, data, ["tidal-a", "spotify-a", "tidal-a"])
    assert seeded.account_sets == ("tidal-a", "spotify-a")
    assert seeded.providers == {"tidal-a": ["tidal--t"], "spotify-a": ["spotify--a"]}


def test_credentials_in_values_come_along(
    config: LabConfig, tmp_path: Path, keys: dict[str, str]
) -> None:
    """A provider that keeps its password as an encrypted setting is a credential provider too."""
    path = config.accounts["tidal-a"] / "settings.json"
    settings = json.loads(path.read_text())
    subsonic = _provider("opensubsonic", "opensubsonic--s", {})
    subsonic["values"] = {"password": _encrypt(keys["tidal-a"], "subsonic-pass")}
    settings["providers"]["opensubsonic--s"] = subsonic
    path.write_text(json.dumps(settings))
    data = tmp_path / "data"
    data.mkdir()
    seeded = haos_data.build(config, data, ["spotify-a", "tidal-a"])
    assert seeded.providers["tidal-a"] == ["tidal--t", "opensubsonic--s"]
    values = _settings(data)["providers"]["opensubsonic--s"]["values"]
    assert _decrypt(keys["spotify-a"], values["password"]) == "subsonic-pass"


def test_a_provider_that_needs_a_run_service(config: LabConfig, tmp_path: Path) -> None:
    """YT Music needs its PO token server, which only music runs start, so the app refuses it."""
    path = config.accounts["tidal-a"] / "settings.json"
    settings = json.loads(path.read_text())
    settings["providers"]["ytmusic--y"] = _provider("ytmusic", "ytmusic--y", {})
    path.write_text(json.dumps(settings))
    data = tmp_path / "data"
    data.mkdir()
    with pytest.raises(ValueError, match="cannot run ytmusic"):
        haos_data.build(config, data, ["tidal-a"])


def test_player_providers_of_a_set_stay_out(config: LabConfig, tmp_path: Path) -> None:
    """A set's DLNA would find the bench's speakers; those every server loads stay."""
    path = config.accounts["spotify-a"] / "settings.json"
    settings = json.loads(path.read_text())
    for domain in ("dlna", "sendspin", "sync_group"):
        settings["providers"][domain] = _provider(domain, domain, {}) | {"type": "player"}
    settings["providers"]["spotify_connect"] = _provider("spotify_connect", "sc", {}) | {
        "type": "plugin"
    }
    path.write_text(json.dumps(settings))
    data = tmp_path / "data"
    data.mkdir()
    haos_data.build(config, data, ["spotify-a"])
    assert sorted(_settings(data)["providers"]) == [
        "mcp_server",
        "sendspin",
        "spotify--a",
        "spotify_connect",
        "sync_group",
    ]


def test_a_pairing_sets_its_server_id(config: LabConfig, tmp_path: Path) -> None:
    """The devices' pairing comes along under the server id they were paired under."""
    data = tmp_path / "data"
    data.mkdir()
    paired = Pairing("2" * 32, {"airplay--abc": {"credentials": "x"}})
    haos_data.build(config, data, ["spotify-a"], paired)
    settings = _settings(data)
    assert settings["server_id"] == "2" * 32
    assert settings["player_protocols"]["airplay--abc"]["setup_data"] == {"credentials": "x"}


def test_seeded_round_trip() -> None:
    """What `up` keeps for `down` reads back, without the token."""
    seeded = haos_data.Seeded("secret", ("spotify-a",), {"spotify-a": ["spotify--a"]})
    assert "secret" not in seeded.to_json()
    assert haos_data.Seeded.from_json(seeded.to_json()) == haos_data.Seeded(
        "", ("spotify-a",), {"spotify-a": ["spotify--a"]}
    )


def _app_settings(config: LabConfig, tmp_path: Path) -> tuple[haos_data.Seeded, dict[str, Any]]:
    data = tmp_path / "data"
    data.mkdir()
    seeded = haos_data.build(config, data, ["spotify-a", "tidal-a"])
    return seeded, _settings(data)


def test_unchanged_credentials_stay(config: LabConfig, tmp_path: Path) -> None:
    """Credentials the app did not change leave the goldens as they are."""
    before = (config.accounts["tidal-a"] / "settings.json").read_text()
    seeded, app = _app_settings(config, tmp_path)
    assert haos_data.write_back(config, seeded, app) == []
    assert (config.accounts["tidal-a"] / "settings.json").read_text() == before


def test_renewed_credentials_go_back_with_their_sets_key(
    config: LabConfig, tmp_path: Path, keys: dict[str, str]
) -> None:
    """A renewed token goes back into its set, encrypted with that set's key."""
    seeded, app = _app_settings(config, tmp_path)
    app_key = app[haos_data.ENCRYPTION_KEY]
    spotify = app["providers"]["spotify--a"]["setup_data"]
    spotify["refresh_token_global"] = _encrypt(app_key, "spotify-renewed")
    tidal = app["providers"]["tidal--t"]["setup_data"]
    tidal["refresh_token"] = _encrypt(app_key, "tidal-renewed")
    tidal["expiry_time"] = 2.0
    # a setting changed by hand is no credential and stays in the app, as does setup data that
    # is no credential
    app["providers"]["tidal--t"]["values"] = {"quality": "low"}
    spotify["audiobooks_supported"] = True
    (config.accounts["tidal-a"] / "settings.json").chmod(0o640)

    written = haos_data.write_back(config, seeded, app)

    assert written == ["spotify-a/spotify--a", "tidal-a/tidal--t"]
    spotify_golden = _settings(config.accounts["spotify-a"])["providers"]["spotify--a"]
    assert _decrypt(keys["spotify-a"], spotify_golden["setup_data"]["refresh_token_global"]) == (
        "spotify-renewed"
    )
    tidal_golden = _settings(config.accounts["tidal-a"])["providers"]["tidal--t"]
    assert _decrypt(keys["tidal-a"], tidal_golden["setup_data"]["refresh_token"]) == "tidal-renewed"
    assert _decrypt(keys["tidal-a"], tidal_golden["setup_data"]["auth_token"]) == "tidal-auth"
    # plain setup data stays: a stale expiry only makes the next server renew the token early
    assert tidal_golden["setup_data"]["expiry_time"] == 1.0
    assert tidal_golden["values"] == {}
    assert spotify_golden["setup_data"]["audiobooks_supported"] is False
    # the golden keeps its mode
    assert (config.accounts["tidal-a"] / "settings.json").stat().st_mode & 0o777 == 0o640
