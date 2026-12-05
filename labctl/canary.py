"""Soloist canary: notice a new Soloist build on Spotify's CDN and report how the gates took it.

Spotify serves only the newest build per architecture and replaces it without notice. The canary
keeps the last build it saw in `soloist-canary/state.json` under the lab root. It reads the
archive in a temporary directory only: Spotify forbids redistributing it, so the lab keeps
neither the archive nor the binary.
"""

from __future__ import annotations

import contextlib
import difflib
import fcntl
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from urllib.request import Request, urlopen

from labctl import runs

CDN_URL = "https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz"
STATE_FILE = "state.json"
LOCK_FILE = ".lock"
# Music Assistant's install in its data dir; without it the server downloads the newest build
INSTALL_DIR = "soloist"
INSTALL_META = "soloist.meta.json"
BINARY = "soloist"
CHANGELOG = "CHANGELOG.md"
HTTP_TIMEOUT_S = 60
VERSION_TIMEOUT_S = 10
# pytest's exit code when it collected nothing
NO_TESTS_COLLECTED = 5
# the message goes to a phone: the new release and entry headings, not their text
MAX_CHANGELOG_LINES = 8
MAX_ERROR_CHARS = 200
# `soloist 2.0.0.5 build 1796407327 (20261204) (g9ed23c064a) (linux/x86_64)`
VERSION = re.compile(r"soloist (\S+)")
BUILD_DATE = re.compile(r"\((\d{4})(\d{2})(\d{2})\)")


class Change(StrEnum):
    """How the CDN's build compares with the stored one."""

    FIRST = "first"
    SAME = "same"
    NEW = "new"


class Busy(Exception):
    """Another canary call holds the lock."""


@dataclass(frozen=True)
class Build:
    """A Soloist build: the CDN's etag of its archive, its `--version` line and its changelog."""

    etag: str
    version_line: str
    changelog: str

    @property
    def version(self) -> str:
        """Version number such as `2.0.0.5`, or the whole version line when it has another form."""
        match = VERSION.match(self.version_line)
        return match[1] if match else self.version_line

    @property
    def build_date(self) -> str | None:
        """Build date as `YYYY-MM-DD`, None when the version line carries none."""
        match = BUILD_DATE.search(self.version_line)
        return f"{match[1]}-{match[2]}-{match[3]}" if match else None


@dataclass(frozen=True)
class Gate:
    """A Spotify gate: its run, exit code and JUnit totals, or the error that stopped it."""

    ref: str
    run_id: str | None = None
    exit_code: int | None = None
    totals: dict[str, int] | None = None
    error: str | None = None


@contextlib.contextmanager
def locked(directory: Path) -> Iterator[None]:
    """Hold the canary's lock in `directory` for the block; raise Busy when another call has it."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / LOCK_FILE).open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            raise Busy from err
        yield


def load_state(path: Path) -> Build | None:
    """Return the stored build, None before the first call stored one."""
    try:
        return Build(**json.loads(path.read_text()))
    except FileNotFoundError:
        return None


def save_state(path: Path, build: Build) -> None:
    """Store `build` as the last one seen."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(build), indent=2) + "\n")
    os.replace(tmp, path)


def remote_etag(url: str = CDN_URL) -> str:
    """Return the etag the CDN gives for the archive now."""
    with urlopen(_request(url, method="HEAD"), timeout=HTTP_TIMEOUT_S) as response:
        return _etag(response.headers.get("ETag"))


def compare(stored: Build | None, etag: str) -> Change:
    """Compare the CDN's etag with the stored build."""
    if stored is None:
        return Change.FIRST
    return Change.SAME if stored.etag == etag else Change.NEW


def fetch_build(url: str = CDN_URL) -> Build:
    """Download the archive and read its version and changelog; nothing of it is kept."""
    with tempfile.TemporaryDirectory(prefix="soloist-canary-") as tmp:
        directory = Path(tmp)
        archive = directory / "soloist.tar.gz"
        with urlopen(_request(url), timeout=HTTP_TIMEOUT_S) as response, archive.open("wb") as out:
            etag = _etag(response.headers.get("ETag"))
            shutil.copyfileobj(response, out)
        binary = directory / BINARY
        with tarfile.open(archive) as tar:
            binary.write_bytes(_member(tar, BINARY))
            changelog = _member(tar, CHANGELOG).decode() if CHANGELOG in tar.getnames() else ""
        binary.chmod(0o700)
        version_line = subprocess.run(
            [str(binary), "--version"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT_S,
            check=True,
        ).stdout.strip()
    return Build(etag, version_line, changelog)


def remove_install(data_dir: Path) -> None:
    """Delete the Soloist install in a server data dir, so the server downloads the newest build."""
    install = data_dir / INSTALL_DIR
    if install.exists():
        # the server writes it as root
        runs.chown_to_me(install)
        shutil.rmtree(install)


def installed_version(data_dir: Path) -> str | None:
    """Return the `--version` line Music Assistant recorded for its install, None without one."""
    try:
        meta = json.loads((data_dir / INSTALL_DIR / INSTALL_META).read_text())
    except FileNotFoundError:
        return None
    version: str | None = meta.get("version_raw")
    return version


def changelog_additions(old: str, new: str) -> list[str]:
    """Return the headings `new` adds to `old` without their `#`, else the lines it adds."""
    old_lines, new_lines = old.splitlines(), new.splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    added = [
        line.strip()
        for tag, _, _, start, end in matcher.get_opcodes()
        if tag in ("insert", "replace")
        for line in new_lines[start:end]
        if line.strip()
    ]
    headings = [line.lstrip("#").strip() for line in added if line.startswith("#")]
    return headings or added


def message(
    build: Build,
    previous: Build | None,
    gates: Iterable[Gate],
    installed: str | None,
    test: bool = False,
) -> tuple[str, str]:
    """Return the title and text of the notification about a new build.

    `installed` is the version line of the set's install after the first gate, which downloaded
    the build itself.
    """
    title = f"New Soloist build {build.version}"
    built = f"Built {build.build_date}" if build.build_date else "Build date unknown"
    lines = [f"{built}, replaces {previous.version}." if previous else f"{built}."]
    additions = changelog_additions(previous.changelog if previous else "", build.changelog)
    if additions:
        lines += ["Changelog:", *additions[:MAX_CHANGELOG_LINES]]
        if len(additions) > MAX_CHANGELOG_LINES:
            lines.append(f"and {len(additions) - MAX_CHANGELOG_LINES} more")
    else:
        lines.append("Changelog: nothing new")
    if installed != build.version_line:
        lines.append(f"After the first gate the set runs {installed or 'no Soloist'}.")
    lines += [_gate_line(gate) for gate in gates]
    return f"Test: {title}" if test else title, "\n".join(lines)


def notify(url: str, title: str, text: str) -> None:
    """POST `{"title": ..., "message": ...}` as JSON to a webhook."""
    body = json.dumps({"title": title, "message": text}).encode()
    request = _request(url, method="POST", data=body)
    request.add_header("Content-Type", "application/json")
    with urlopen(request, timeout=HTTP_TIMEOUT_S):
        pass


def _gate_line(gate: Gate) -> str:
    """Return one gate's line of the message."""
    if gate.error is not None:
        error = gate.error.splitlines()[0] if gate.error else ""
        line = f"{gate.ref}: ERROR {error[:MAX_ERROR_CHARS]}"
        return f"{line}, run {gate.run_id}" if gate.run_id else line
    if gate.exit_code == 0:
        outcome = "passed"
    elif gate.exit_code == 1 and gate.totals is not None:
        failed = gate.totals["failures"] + gate.totals["errors"]
        outcome = f"FAILED {failed} of {gate.totals['tests']}"
    elif gate.exit_code == NO_TESTS_COLLECTED:
        outcome = "no tests collected"
    else:
        outcome = f"FAILED, exit {gate.exit_code}"
    return f"{gate.ref}: {outcome}, run {gate.run_id}"


def _request(url: str, method: str = "GET", data: bytes | None = None) -> Request:
    """Return a request with the lab's user agent."""
    return Request(url, data=data, headers={"User-Agent": "ma-lab"}, method=method)


def _etag(value: str | None) -> str:
    """Return an etag header value; a build without one cannot be told apart from the next."""
    if not value:
        msg = "the Soloist CDN sent no etag"
        raise RuntimeError(msg)
    return value


def _member(tar: tarfile.TarFile, name: str) -> bytes:
    """Return the content of a regular file in the archive."""
    member = tar.extractfile(name)
    if member is None:
        msg = f"{name} in the Soloist archive is not a file"
        raise RuntimeError(msg)
    return member.read()
