"""The data dir of the MA dev app on a session's HAOS, seeded the way a run's is.

`build` puts together a data dir from the golden of runs without an account set, or from the
goldens of account sets, and stores the pairing of the session's bench devices in it. The dev app
then boots onboarded, with the lab admin and its token, the sets' providers logged in and the
devices paired.

A provider may get new credentials while the app runs, as Spotify does when it renews a refresh
token, which ends the old one. `write_back` therefore puts the credentials the app ends with back
into each set's golden, so music runs keep working after the session.

The server encrypts credentials with the `encryption_key` in its settings. Each set has its own
key, so the credentials of a set that is not the first are encrypted again with the first set's
key here, and again with their own on the way back.
"""

from __future__ import annotations

import json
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
        token = (first.parent / seed.TOKEN_FILE).read_text().strip()
        seeded = Seeded(token, tuple(account_sets), {account_sets[0]: []})
        seeded.providers[account_sets[0]] = _credential_providers(settings)
        for name in account_sets[1:]:
            seeded.providers[name] = _add_set(settings, first, config.accounts[name], data_dir)
    (data_dir / seed.SETTINGS_FILE).write_text(json.dumps(settings, indent=2))
    if paired is not None:
        seed.store_pairing(data_dir, paired)
    return seeded


def write_back(config: LabConfig, seeded: Seeded, app_settings: dict[str, Any]) -> list[str]:
    """Put the credentials the app ends with back into each set's golden.

    Only a provider whose credentials changed is written, re-encrypted with its set's key.
    Returns the instance ids written, as `<set>/<instance id>`.
    """
    app_fernet = Fernet(app_settings[ENCRYPTION_KEY].encode())
    written: list[str] = []
    for name in seeded.account_sets:
        golden = config.accounts[name]
        settings = _settings(golden)
        fernet = _fernet(settings, golden)
        changed = False
        for iid in seeded.providers.get(name, []):
            ours = app_settings["providers"].get(iid, {}).get("setup_data")
            theirs = settings["providers"].get(iid, {}).get("setup_data")
            if not ours or theirs is None:
                continue
            if _decrypted(ours, app_fernet) == _decrypted(theirs, fernet):
                continue
            conf = {"setup_data": json.loads(json.dumps(ours))}
            _reencrypt(conf, app_fernet, fernet)
            settings["providers"][iid]["setup_data"] = conf["setup_data"]
            written.append(f"{name}/{iid}")
            changed = True
        if changed:
            path = golden / seed.SETTINGS_FILE
            tmp = path.with_suffix(".json.haos")
            tmp.write_text(json.dumps(settings, indent=2))
            # the golden keeps its mode, whatever the umask of the writer
            tmp.chmod(stat.S_IMODE(path.stat().st_mode))
            tmp.replace(path)
    return written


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
    """Return the instance ids of the providers whose setup data holds encrypted credentials."""
    return [
        iid
        for iid, conf in settings.get("providers", {}).items()
        if any(_encrypted(value) for value in (conf.get("setup_data") or {}).values())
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


def _decrypted(setup_data: dict[str, Any], fernet: Fernet) -> dict[str, Any]:
    """Return setup data with its encrypted values decrypted, to compare it across keys."""
    return {
        key: fernet.decrypt(value.removeprefix(ENCRYPTED).encode()).decode()
        if _encrypted(value)
        else value
        for key, value in setup_data.items()
    }
