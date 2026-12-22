"""Frontend builds: a frontend ref resolved through its mirror and built once per sha.

`lab run --frontend <ref>` has the run's server serve a frontend built from the ref instead of
the one the server pins. A build runs the ref's own code, so it runs in a throwaway node
container as the invoking user, with nothing mounted but its workspace. The workspace takes
about 650 MB and the build about 3.6 GB of memory at its peak, so it sits on the host's own disk,
never on a tmpfs `/tmp` or the shared volume, and goes after the build.

The shared cache gets only the build's static files, about 21 MB, published by rename, with the
lab's own `__init__.py`: the server imports the package, and must run no Python of the ref. Each
run serves a copy of its own, hard links into the cache, which pruning the cache never reaches.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import secrets
import shutil
import stat
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from labctl import refs
from labctl.config import LabConfig

# the Node version the frontend's release workflow builds with
NODE_IMAGE = "node:22"
# vite's outDir, the Python package the server imports the frontend from
PACKAGE = "music_assistant_frontend"
# vue-tsc only checks types and takes about two thirds of the build, so the lab runs vite alone
# when the build script is this
TYPE_CHECKED_BUILD = "vue-tsc --noEmit && vite build"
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
    sha and version. Builds run one at a time across the lab, so a run that waits for another
    run's build of the same sha finds it in the cache.
    """
    cache = config.cache_dir / "frontend"
    with _locked(cache):
        refs.sync_mirror(config.frontend_upstream, config.frontend_mirror)
        sha = refs.resolve(config.frontend_mirror, ref)
        version = refs.describe(config.frontend_mirror, sha)
        built = _ensure(config, sha, version, on_build)
    return Frontend(ref, sha, version, cache / sha / PACKAGE), built


def pin(
    config: LabConfig,
    served: Frontend,
    target: Path,
    on_build: Callable[[str, str], None] | None = None,
) -> Path:
    """Give a run its own copy of the build of `served` in `target`; return its package there.

    The copy is hard links into the cache where the file system allows, so it costs no room, and
    pruning the cache never takes a file a run serves. A build that left the cache since
    `prepare`, as while the run waited for its lease, is built again, after calling `on_build`.
    """
    with _locked(config.cache_dir / "frontend"):
        _ensure(config, served.sha, served.version, on_build)
        package = target / PACKAGE
        shutil.copytree(served.package, package, symlinks=True, copy_function=_link)
    return package


def prune(cache: Path, keep: int) -> list[str]:
    """Remove all but the `keep` builds used last, and what failed builds left; return the shas.

    Runs serve copies of their own, so a build can go while runs use it. Call it under the lock.
    """
    builds = sorted(
        (path for path in cache.iterdir() if path.is_dir() and not path.name.startswith(".")),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    # under the lock no build is publishing, so a staged one is what an interrupted build left
    for path in [*builds[keep:], *cache.glob(".build-*")]:
        shutil.rmtree(path)
    return [path.name for path in builds[keep:]]


def build_command(workspace: Path, script: str, name: str) -> list[str]:
    """Return the docker command that installs and builds the frontend in `workspace`/src.

    `script` is the ref's build script and `name` the container's name.
    """
    # vue-tsc --noEmit writes nothing, so vite alone builds the same package
    build = "pnpm exec vite build" if script == TYPE_CHECKED_BUILD else "pnpm build"
    install = "pnpm install --frozen-lockfile --store-dir /work/store"
    steps = f"cd /work/src && corepack {install} && corepack {build}"
    return [
        *("docker", "run", "--rm", "--init", "--name", name),
        *("--user", f"{os.getuid()}:{os.getgid()}"),
        # everything the build writes stays in the workspace
        *("-e", "HOME=/work/home", "-e", "COREPACK_HOME=/work/corepack"),
        *("-e", "COREPACK_ENABLE_DOWNLOAD_PROMPT=0", "-e", "CI=true"),
        # the export has no .git for husky's hooks
        *("-e", "HUSKY=0"),
        *("-v", f"{workspace}:/work"),
        *(NODE_IMAGE, "bash", "-c", steps),
    ]


def _ensure(
    config: LabConfig, sha: str, version: str, on_build: Callable[[str, str], None] | None
) -> bool:
    """Have a complete build of `sha` in the cache, used last; return whether it was built.

    Call it under the lock.
    """
    cache = config.cache_dir / "frontend"
    build = cache / sha
    built = not _complete(build)
    if built:
        # an entry that lost files
        shutil.rmtree(build, ignore_errors=True)
        if on_build is not None:
            on_build(sha, version)
        _build(config.frontend_mirror, sha, build)
    # its last use, which pruning goes by
    os.utime(build)
    prune(cache, KEPT_BUILDS)
    return built


def _complete(build: Path) -> bool:
    """Return whether a cache entry has the frontend's index and the lab's own `__init__.py`."""
    package = build / PACKAGE
    shim = package / "__init__.py"
    return (package / "index.html").is_file() and shim.is_file() and shim.read_text() == SHIM


def _build(mirror: Path, sha: str, target: Path) -> None:
    """Build the frontend at `sha` and publish its static files with the lab's shim at `target`."""
    with tempfile.TemporaryDirectory(prefix="lab-frontend-", dir=WORK_DIR) as tmp:
        # the container gets the workspace only; its log stays out of the container's reach
        workspace, log = Path(tmp) / "work", Path(tmp) / "build.log"
        src = workspace / "src"
        _export(mirror, sha, src)
        script = json.loads((src / "package.json").read_text())["scripts"]["build"]
        returncode = _run_build(workspace, script, sha, log)
        if returncode != 0:
            msg = f"frontend build of {sha[:12]} failed with exit {returncode}:\n{_tail(log)}"
            raise RuntimeError(msg)
        _check_files(src, sha)
        if not (src / PACKAGE / "index.html").is_file():
            msg = f"frontend build of {sha[:12]} wrote no {PACKAGE}/index.html"
            raise RuntimeError(msg)
        # the workspace is on another file system, so the package is copied next to its place
        # first and then renamed into it
        staged = target.with_name(f".build-{sha}-{secrets.token_hex(3)}")
        try:
            shutil.copytree(
                src / PACKAGE,
                staged / PACKAGE,
                symlinks=True,
                ignore=shutil.ignore_patterns(*CODE),
            )
            (staged / PACKAGE / "__init__.py").write_text(SHIM)
            staged.rename(target)
        finally:
            shutil.rmtree(staged, ignore_errors=True)


def _run_build(workspace: Path, script: str, sha: str, log: Path) -> int:
    """Run the build container on `workspace` with the ref's build `script`; return its exit.

    Its output, stderr included, goes to `log`.
    """
    name = f"lab-frontend-{sha[:12]}-{secrets.token_hex(2)}"
    command = build_command(workspace, script, name)
    try:
        with log.open("wb") as output:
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
        # --rm removes it once it exits, but not when this process is interrupted or times out
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)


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
def _locked(cache: Path) -> Iterator[None]:
    """Hold the lock of the frontend mirror and cache for the block."""
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
