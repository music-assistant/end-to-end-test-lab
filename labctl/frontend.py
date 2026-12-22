"""Frontend builds: a frontend ref resolved through its mirror and built once per sha.

`lab run --frontend <ref>` has the run's server serve a frontend built from the ref instead of
the one the server pins. A build runs the ref's own code, so it runs in a throwaway node
container as the invoking user, with nothing mounted but its workspace. The workspace takes
about 650 MB and the build about 3.6 GB of memory at its peak, so it sits on the host's own disk,
never on a tmpfs `/tmp` or the shared volume, and goes after the build.

The shared cache gets only the build's static files, about 21 MB, published by rename, with the
lab's own `__init__.py`: the server imports the package, and must run no Python of the ref. Each
run serves a copy of its own, hard links into the cache, which pruning the cache never reaches.

Two locks guard the cache. The build lock is held for the mirror's fetch, a resolve and a build,
which takes minutes; the cache lock only to check, publish, link or prune an entry, which takes
moments. A run links its build under its lease, so it takes the cache lock alone and never waits
for another sha's build; only a build that left the cache since `prepare` takes the build lock.

A stop of the lab's process, as SIGTERM or the SIGHUP of a dropped ssh session, while a container
builds still removes the container and the workspace. What a harder end leaves, the next builder
removes before its own build.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import secrets
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import FrameType

from labctl import refs
from labctl.config import LabConfig

LOGGER = logging.getLogger(__name__)

# the Node version the frontend's release workflow builds with
NODE_IMAGE = "node:22"
# vite's outDir, the Python package the server imports the frontend from
PACKAGE = "music_assistant_frontend"
# vue-tsc only checks types and takes about two thirds of the build, so the lab runs vite alone
# when the build script is this and no prebuild or postbuild script goes with it
TYPE_CHECKED_BUILD = "vue-tsc --noEmit && vite build"
# the scripts `pnpm build` runs around the build script
LIFECYCLE_SCRIPTS = ("prebuild", "postbuild")
# the build container's memory, swap included: a runaway build hits its own limit, instead of
# squeezing the session's runs
BUILD_MEMORY = "4g"
# on the host's own disk: a session's /tmp is a tmpfs, where a build filled its swap
WORK_DIR = Path("/var/tmp")
# a build takes about 75 s, plus the node image's pull on a fresh host
BUILD_TIMEOUT_S = 20 * 60
# how many builds the cache keeps, by their last use
KEPT_BUILDS = 5
# what a failed build's error shows of its log: its last lines, read from at most its last bytes
ERROR_LINES = 40
ERROR_BYTES = 64 * 1024
# what the build may bring that the server would import or load, which the cache leaves out
CODE = ("*.py", "*.pyc", "*.pyd", "*.so", "__pycache__")
# what the names of build containers and workspaces start with, before the lab's identity
PREFIX = "lab-frontend-"
# the signals that end the lab's process without cleaning up, as a stop or a dropped ssh session
# sends; while a container builds they raise SystemExit instead
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
# in the cache dir: the lock held for a fetch, resolve and build, the one held for the entries,
# and where a build is staged before its publish, which pruning never touches
BUILD_LOCK = ".build.lock"
CACHE_LOCK = ".lock"
STAGING = ".staging"
# the package's `__init__.py` in the cache: the server only calls `where()`, as the frontend's own
# `public/__init__.py` defines it
SHIM = '''"""A frontend build the lab serves; the lab wrote this file, not the frontend ref."""

from pathlib import Path


def where() -> Path:
    """Return the directory of the frontend's files."""
    return Path(__file__).parent
'''


@dataclass(frozen=True)
class Frontend:
    """A frontend ref resolved to a sha, its version and its built package in the cache."""

    ref: str
    sha: str
    # the newest release tag reachable from the sha, with the commits since
    version: str
    package: Path

    def record(self) -> dict[str, str]:
        """Return what run.json and summary.json record of it."""
        return {"ref": self.ref, "sha": self.sha, "version": self.version}


def prepare(
    config: LabConfig, ref: str, on_build: Callable[[str, str], None] | None = None
) -> tuple[Frontend, bool]:
    """Resolve `ref` through the frontend mirror and return its build, and whether it was built.

    The cache has one build per sha; a miss builds it first, after calling `on_build` with the
    sha and version. Builds run one at a time across the lab, under the build lock, so a run that
    waits for another run's build of the same sha finds it in the cache.
    """
    cache = config.cache_dir / "frontend"
    with _locked(cache / BUILD_LOCK):
        refs.sync_mirror(config.frontend_upstream, config.frontend_mirror)
        sha = refs.resolve(config.frontend_mirror, ref)
        version = refs.describe(config.frontend_mirror, sha)
        built = _build_once(config, sha, version, on_build)
    return Frontend(ref, sha, version, cache / sha / PACKAGE), built


def pin(
    config: LabConfig,
    served: Frontend,
    target: Path,
    on_build: Callable[[str, str], None] | None = None,
) -> Path:
    """Give a run its own copy of the build of `served` in `target`; return its package there.

    The copy is hard links into the cache where the file system allows, so it costs no room, and
    pruning the cache never takes a file a run serves. It takes the cache lock only, so a run
    never waits for the build of another sha. A build that left the cache since `prepare`, as
    while the run waited for its lease, is built again under the build lock, after calling
    `on_build`.
    """
    cache = config.cache_dir / "frontend"
    package = target / PACKAGE
    if _link_build(cache, served.sha, package):
        return package
    with _locked(cache / BUILD_LOCK):
        _build_once(config, served.sha, served.version, on_build)
    if _link_build(cache, served.sha, package):
        return package
    msg = f"frontend build of {served.sha[:12]} left the cache again before its run linked it"
    raise RuntimeError(msg)


def prune(cache: Path, keep: int) -> list[str]:
    """Remove all but the `keep` builds used last; return their shas.

    Runs serve copies of their own, so a build can go while runs use it. Call it under the cache
    lock. It leaves the staging dir, which only a builder clears, under the build lock.
    """
    builds = sorted(
        (path for path in cache.iterdir() if path.is_dir() and not path.name.startswith(".")),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for path in builds[keep:]:
        shutil.rmtree(path)
    return [path.name for path in builds[keep:]]


def build_command(workspace: Path, scripts: Mapping[str, str], name: str) -> list[str]:
    """Return the docker command that installs and builds the frontend in `workspace`/src.

    `scripts` are the ref's package.json scripts and `name` the container's name.
    """
    # vue-tsc --noEmit writes nothing, so vite alone builds the same package, unless pnpm would
    # run more around the build script
    vite_alone = scripts.get("build") == TYPE_CHECKED_BUILD and not any(
        script in scripts for script in LIFECYCLE_SCRIPTS
    )
    build = "pnpm exec vite build" if vite_alone else "pnpm build"
    install = "pnpm install --frozen-lockfile --store-dir /work/store"
    steps = f"cd /work/src && corepack {install} && corepack {build}"
    return [
        *("docker", "run", "--rm", "--init", "--name", name),
        *("--user", f"{os.getuid()}:{os.getgid()}"),
        *("--memory", BUILD_MEMORY, "--memory-swap", BUILD_MEMORY),
        # everything the build writes stays in the workspace
        *("-e", "HOME=/work/home", "-e", "COREPACK_HOME=/work/corepack"),
        *("-e", "COREPACK_ENABLE_DOWNLOAD_PROMPT=0", "-e", "CI=true"),
        # the export has no .git for husky's hooks
        *("-e", "HUSKY=0"),
        *("-v", f"{workspace}:/work"),
        *(NODE_IMAGE, "bash", "-c", steps),
    ]


def _build_once(
    config: LabConfig, sha: str, version: str, on_build: Callable[[str, str], None] | None
) -> bool:
    """Have a complete build of `sha` in the cache, used last; return whether it was built.

    Call it under the build lock: it checks the cache again, as another builder may have built
    the sha meanwhile, and holds the cache lock only for that check and for the publish.
    """
    cache = config.cache_dir / "frontend"
    build = cache / sha
    with _locked(cache / CACHE_LOCK):
        if _complete(build):
            # its last use, which pruning goes by
            os.utime(build)
            return False
    if on_build is not None:
        on_build(sha, version)
    # only a builder uses it, under the build lock, so what it holds an interrupted build left
    staging = cache / STAGING
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    prefix = _prefix(config)
    _remove_orphans(prefix)
    try:
        staged = staging / sha
        _build(config.frontend_mirror, sha, staged, prefix)
        with _locked(cache / CACHE_LOCK):
            # an entry that lost files
            shutil.rmtree(build, ignore_errors=True)
            staged.rename(build)
            os.utime(build)
            prune(cache, KEPT_BUILDS)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return True


def _link_build(cache: Path, sha: str, package: Path) -> bool:
    """Link a complete build of `sha` to `package` under the cache lock; return whether it was."""
    build = cache / sha
    with _locked(cache / CACHE_LOCK):
        if not _complete(build):
            return False
        os.utime(build)
        shutil.copytree(build / PACKAGE, package, symlinks=True, copy_function=_link)
    return True


def _complete(build: Path) -> bool:
    """Return whether a cache entry has the frontend's index and the lab's own `__init__.py`."""
    package = build / PACKAGE
    shim = package / "__init__.py"
    return (package / "index.html").is_file() and shim.is_file() and shim.read_text() == SHIM


def _prefix(config: LabConfig) -> str:
    """Return what the names of this lab's build containers and workspaces start with.

    It holds the lab's identity, its cache dir, whose build lock covers only its own builds: two
    labs on one host never remove each other's.
    """
    identity = hashlib.sha256(str(config.cache_dir.resolve()).encode()).hexdigest()[:8]
    return f"{PREFIX}{identity}-"


def _build(mirror: Path, sha: str, staged: Path, prefix: str) -> None:
    """Build the frontend at `sha` and stage its static files with the lab's shim in `staged`.

    The container's and workspace's names start with `prefix`.
    """
    with tempfile.TemporaryDirectory(prefix=prefix, dir=WORK_DIR) as tmp:
        # the container gets the workspace only; its log stays out of the container's reach
        workspace, log = Path(tmp) / "work", Path(tmp) / "build.log"
        src = workspace / "src"
        _export(mirror, sha, src)
        scripts = json.loads((src / "package.json").read_text()).get("scripts", {})
        returncode = _run_build(workspace, scripts, sha, log, prefix)
        if returncode != 0:
            # what docker returns when the memory cap's OOM killer stopped the build
            killed = f" (killed, likely at its {BUILD_MEMORY} cap)" if returncode == 137 else ""
            msg = f"frontend build of {sha[:12]} failed with exit {returncode}{killed}:\n"
            msg += _tail(log)
            raise RuntimeError(msg)
        _check_files(src, sha)
        if not (src / PACKAGE / "index.html").is_file():
            msg = f"frontend build of {sha[:12]} wrote no {PACKAGE}/index.html"
            raise RuntimeError(msg)
        # the workspace is on another file system, so the package is copied next to the cache
        # first, to be renamed into it
        shutil.copytree(
            src / PACKAGE, staged / PACKAGE, symlinks=True, ignore=shutil.ignore_patterns(*CODE)
        )
        (staged / PACKAGE / "__init__.py").write_text(SHIM)


def _run_build(
    workspace: Path, scripts: Mapping[str, str], sha: str, log: Path, prefix: str
) -> int:
    """Run the build container of `sha` on `workspace` with the ref's `scripts`; return its exit.

    Its name starts with `prefix`, and its output, stderr included, goes to `log`.
    """
    name = f"{prefix}{sha[:12]}-{secrets.token_hex(2)}"
    command = build_command(workspace, scripts, name)
    try:
        with _stopped_by_signals(), log.open("wb") as output:
            return subprocess.run(
                command,
                check=False,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=BUILD_TIMEOUT_S,
            ).returncode
    except subprocess.TimeoutExpired as err:
        msg = f"frontend build of {sha[:12]} still running after {BUILD_TIMEOUT_S} s, stopped"
        raise RuntimeError(msg) from err
    finally:
        # --rm removes it once it exits, but not when this process is interrupted, stopped or
        # times out
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)


@contextlib.contextmanager
def _stopped_by_signals() -> Iterator[None]:
    """Raise SystemExit on SIGTERM and SIGHUP in the block, so the cleanup after it runs.

    Only for a signal with its default handler, which ends the process without any cleanup, and
    only in the main thread, which Python delivers signals to. Ctrl-C raises KeyboardInterrupt
    already. The handlers are back as they were after the block.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {
        signum: signal.signal(signum, _exit_on_signal)
        for signum in STOP_SIGNALS
        if signal.getsignal(signum) == signal.SIG_DFL
    }
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _exit_on_signal(signum: int, frame: FrameType | None) -> None:
    """End the process as the signal would, but through the cleanup on the way out."""
    raise SystemExit(128 + signum)


def _remove_orphans(prefix: str) -> None:
    """Remove the containers and workspaces of builds whose process ended without cleaning up.

    Only this lab's, whose names start with `prefix`. Call it under the build lock: then none of
    its builds runs on this host, so all there are are orphans.
    """
    listed = subprocess.run(
        ["docker", "ps", "-a", "--filter", f"name=^{prefix}", "-q"],
        check=False,
        capture_output=True,
        text=True,
    )
    containers = listed.stdout.split() if listed.returncode == 0 else []
    if containers:
        subprocess.run(["docker", "rm", "-f", *containers], check=False, capture_output=True)
    workspaces = [path for path in WORK_DIR.glob(f"{prefix}*") if path.is_dir()]
    for path in workspaces:
        shutil.rmtree(path, ignore_errors=True)
    if containers or workspaces:
        LOGGER.warning(
            "frontend: removed %d container(s) and %d workspace(s) of builds that did not finish",
            len(containers),
            len(workspaces),
        )


def _check_files(src: Path, sha: str) -> None:
    """Fail unless the build's package is plain directories and regular files.

    A build could leave a symlink to a file of the host, which a copy would then publish.
    """
    package = src / PACKAGE
    for path in (src, package):
        if path.is_symlink():
            msg = f"frontend build of {sha[:12]} left a symlink: {path.relative_to(src.parent)}"
            raise RuntimeError(msg)
    for root, dirs, files in os.walk(package, followlinks=False):
        for name in [*dirs, *files]:
            path = Path(root) / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                msg = f"frontend build of {sha[:12]} left a symlink: {path.relative_to(src)}"
                raise RuntimeError(msg)
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                msg = f"frontend build of {sha[:12]} left a special file: {path.relative_to(src)}"
                raise RuntimeError(msg)


def _tail(log: Path) -> str:
    """Return the last lines of a build's log, read from at most its last ERROR_BYTES."""
    with log.open("rb") as output:
        output.seek(max(0, output.seek(0, os.SEEK_END) - ERROR_BYTES))
        text = output.read().decode(errors="replace")
    return "\n".join(text.splitlines()[-ERROR_LINES:])


def _export(mirror: Path, sha: str, src: Path) -> None:
    """Write the tree of `sha` into `src`, without the mirror's history."""
    src.mkdir(parents=True)
    archive = src.with_suffix(".tar")
    subprocess.run(
        ["git", "-C", str(mirror), "archive", "--output", str(archive), sha],
        check=True,
        capture_output=True,
        text=True,
    )
    with tarfile.open(archive) as tar:
        tar.extractall(src, filter="data")
    archive.unlink()


def _link(source: str, target: str) -> None:
    """Hard-link `source` to `target`, or copy it where the two are on different file systems."""
    try:
        os.link(source, target)
    except OSError as err:
        if err.errno != errno.EXDEV:
            raise
        shutil.copy2(source, target)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold the lock in the file `path` for the block: the build lock or the cache lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
