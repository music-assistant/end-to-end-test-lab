"""The data dir of the MA dev app on a session's HAOS, seeded the way a run's is.

`build` puts together a data dir from the golden of runs without an account set, or from the
goldens of account sets, and stores the pairing of the session's bench devices in it. The dev app
then boots onboarded, with the lab admin and its token, the sets' providers logged in and the
devices paired.

A provider may get new credentials while the app runs, as Spotify does when it renews a refresh
token, which ends the old one. `write_back` therefore puts the credentials the app ends with back
into each set's golden, so music runs keep working after the session. Credentials are the
encrypted values of a provider's setup data; the rest of it, such as a playback choice made in
the app, stays in the app.

The server encrypts credentials with the `encryption_key` in its settings. Each set has its own
key, so the credentials of a set that is not the first are encrypted again with the first set's
key here, and again with their own on the way back.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

from labctl import seed
from labctl.config import LabConfig
from labctl.pairing import Pairing

# the prefix of an encrypted value in the server's settings
ENCRYPTED = "_encrypted_"
ENCRYPTION_KEY = "encryption_key"
# providers that need a service a run starts beside the server, which the app does not get:
# YT Music's PO token server
NEEDS_RUN_SERVICES = ("ytmusic",)
# the player providers every server loads by default; a server without them adds them back
DEFAULT_PLAYER_PROVIDERS = ("sendspin", "sync_group")
# what a set's golden keeps that the app does not need: logs, backups and caches
SKIP = (
    "musicassistant.log*",
    "*.backup",
    "settings.json.pre-*",
    ".cache",
)


@dataclass(frozen=True)
class Seeded:
    """What `build` put in a data dir: the lab admin's token and the sets' providers."""

    token: str
    # the account sets in the data dir, first the one its settings come from
    account_sets: tuple[str, ...] = ()
    # instance ids of the providers that hold a set's credentials, by set
    providers: dict[str, list[str]] = field(default_factory=dict)

    def to_json(self) -> str:
        """Serialize for `labctl haos down`, leaving the token out."""
        return json.dumps({"account_sets": self.account_sets, "providers": self.providers})

    @classmethod
    def from_json(cls, text: str) -> Seeded:
        """Read what `to_json` wrote; the token stays empty."""
        raw = json.loads(text)
        return cls("", tuple(raw["account_sets"]), raw["providers"])


def build(
    config: LabConfig,
    data_dir: Path,
    account_sets: Sequence[str] = (),
    paired: Pairing | None = None,
) -> Seeded:
    """Fill the empty `data_dir` for the dev app and return what is in it.

    Without account sets it starts from the golden of runs without one, under a new server id;
    else from the first set's golden, under that set's server id, with the credential providers
    of the other sets added. A pairing sets the server id its devices were paired under.
    """
    # a set named twice is the same set
    account_sets = tuple(dict.fromkeys(account_sets))
    if not account_sets:
        golden = config.golden_dir / "tier1"
        if not (golden / seed.TOKEN_FILE).exists():
            msg = f"no golden at {golden}: a run without an account set builds it"
            raise ValueError(msg)
        shutil.copy2(golden / seed.AUTH_DB, data_dir / seed.AUTH_DB)
        settings = _settings(golden)
        settings["server_id"] = uuid.uuid4().hex
        seeded = Seeded((golden / seed.TOKEN_FILE).read_text().strip())
    else:
        # the first set's server id stays, as in its music runs
        first = config.accounts[account_sets[0]]
        shutil.copytree(first, data_dir, ignore=shutil.ignore_patterns(*SKIP), dirs_exist_ok=True)
        settings = _settings(first)
        # checked now, as `write_back` needs it once the app has renewed a credential
        _fernet(settings, first)
        token = (first.parent / seed.TOKEN_FILE).read_text().strip()
        seeded = Seeded(token, tuple(account_sets), {account_sets[0]: []})
        seeded.providers[account_sets[0]] = _credential_providers(settings)
        for name in account_sets[1:]:
            seeded.providers[name] = _add_set(settings, first, config.accounts[name], data_dir)
    _drop_player_providers(settings)
    if needing := sorted(
        {conf.get("domain") for conf in settings.get("providers", {}).values()}
        & set(NEEDS_RUN_SERVICES)
    ):
        msg = f"the app cannot run {', '.join(needing)}: it needs a service only music runs start"
        raise ValueError(msg)
    (data_dir / seed.SETTINGS_FILE).write_text(json.dumps(settings, indent=2))
    if paired is not None:
        seed.store_pairing(data_dir, paired)
    return seeded


def _drop_player_providers(settings: dict[str, Any]) -> None:
    """Drop the player providers a set's install has, but those every server loads anyway.

    One such as DLNA would find every speaker on the bench network; the session's devices get
    the providers they need once the app runs.
    """
    providers: dict[str, Any] = settings.get("providers", {})
    for instance_id in [
        iid
        for iid, conf in providers.items()
        if conf.get("type") == "player" and conf.get("domain") not in DEFAULT_PLAYER_PROVIDERS
    ]:
        del providers[instance_id]


def write_back(config: LabConfig, seeded: Seeded, app_settings: dict[str, Any]) -> list[str]:
    """Put the credentials the app ends with back into each set's golden.

    A credential is an encrypted value in a provider's setup data. Only one that changed is
    written, encrypted with its set's key; the rest of the golden stays as it is. Returns the
    providers written, as `<set>/<instance id>`.
    """
    app_fernet = Fernet(app_settings[ENCRYPTION_KEY].encode())
    written: list[str] = []
    for name in seeded.account_sets:
        golden = config.accounts[name]
        settings = _settings(golden)
        fernet = _fernet(settings, golden)
        changed = False
        for iid in seeded.providers.get(name, []):
            ours = app_settings["providers"].get(iid, {}).get("setup_data") or {}
            theirs = settings["providers"].get(iid, {}).get("setup_data")
            if theirs is None:
                continue
            renewed = {
                key: plain
                for key, value in ours.items()
                if _encrypted(value)
                and (plain := _decrypt(value, app_fernet)) != _plain(theirs.get(key), fernet)
            }
            for key, plain in renewed.items():
                theirs[key] = ENCRYPTED + fernet.encrypt(plain.encode()).decode()
            if renewed:
                written.append(f"{name}/{iid}")
                changed = True
        if changed:
            _replace(golden / seed.SETTINGS_FILE, json.dumps(settings, indent=2))
    return written


def _replace(path: Path, text: str) -> None:
    """Replace a file atomically, keeping its mode, without the new text ever readable wider."""
    mode = stat.S_IMODE(path.stat().st_mode)
    tmp = path.with_suffix(".json.haos")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode & 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(text)
    tmp.chmod(mode)
    tmp.replace(path)


def _add_set(settings: dict[str, Any], first: Path, golden: Path, data_dir: Path) -> list[str]:
    """Add the credential providers of the set at `golden` that `settings` lacks; return them.

    Their credentials are encrypted again with the key of `settings`, which come from `first`,
    and the provider's own folder in the golden, if any, goes along.
    """
    other = _settings(golden)
    added = [iid for iid in _credential_providers(other) if iid not in settings["providers"]]
    for iid in added:
        conf = json.loads(json.dumps(other["providers"][iid]))
        _reencrypt(conf, _fernet(other, golden), _fernet(settings, first))
        settings["providers"][iid] = conf
        domain_dir = golden / conf["domain"]
        if domain_dir.is_dir() and not (data_dir / conf["domain"]).exists():
            shutil.copytree(domain_dir, data_dir / conf["domain"])
    return added


def _settings(data_dir: Path) -> dict[str, Any]:
    """Return the server settings of a data dir."""
    settings: dict[str, Any] = json.loads((data_dir / seed.SETTINGS_FILE).read_text())
    return settings


def _fernet(settings: dict[str, Any], where: Path) -> Fernet:
    """Return the cipher of a data dir's settings; a set from before the key cannot be merged."""
    key = settings.get(ENCRYPTION_KEY)
    if not isinstance(key, str) or not key:
        msg = f"the settings in {where} have no {ENCRYPTION_KEY}: open and freeze the set again"
        raise ValueError(msg)
    return Fernet(key.encode())


def _credential_providers(settings: dict[str, Any]) -> list[str]:
    """Return the instance ids of the providers that hold encrypted credentials.

    A provider keeps them in its setup data when it logged in, or in its values when it takes a
    password as a setting.
    """
    return [
        iid
        for iid, conf in settings.get("providers", {}).items()
        if any(
            _encrypted(value)
            for section in ("setup_data", "values")
            for value in (conf.get(section) or {}).values()
        )
    ]


def _encrypted(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED)


def _reencrypt(conf: dict[str, Any], old: Fernet, new: Fernet) -> None:
    """Encrypt every encrypted value in a provider's values and setup data with `new` instead."""
    for section in ("values", "setup_data"):
        values = conf.get(section) or {}
        for key, value in values.items():
            if _encrypted(value):
                plain = old.decrypt(value.removeprefix(ENCRYPTED).encode())
                values[key] = ENCRYPTED + new.encrypt(plain).decode()


def _plain(value: object, fernet: Fernet) -> object:
    """Return a value decrypted if it is encrypted, to compare it across keys."""
    return _decrypt(value, fernet) if isinstance(value, str) and _encrypted(value) else value


def _decrypt(value: str, fernet: Fernet) -> str:
    return fernet.decrypt(value.removeprefix(ENCRYPTED).encode()).decode()
