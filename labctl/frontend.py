"""Frontend builds: a frontend ref resolved through its mirror and built once per sha.

`lab run --frontend <ref>` has the run's server serve a frontend built from the ref instead of
the one the server pins. A build runs the ref's own code, so it runs in a throwaway node
container as the invoking user, with nothing mounted but its workspace. The workspace takes
about 650 MB and the build about 3.6 GB of memory at its peak, so it sits on the host's own disk,
never on a tmpfs `/tmp` or the shared volume, and goes after the build. The shared cache gets
only the built package, about 21 MB, published by rename.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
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
# the last lines of a failed build's output that its error shows
ERROR_LINES = 40


@dataclass(frozen=True)
class Frontend:
    """A frontend ref resolved to a sha, its version and the built package the server serves."""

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
    run's build of the same sha finds it in the cache. Afterwards the cache keeps the
    `KEPT_BUILDS` builds used last, and any build used within a kept run's hold.
    """
    cache = config.cache_dir / "frontend"
    with _locked(cache):
        refs.sync_mirror(config.frontend_upstream, config.frontend_mirror)
        sha = refs.resolve(config.frontend_mirror, ref)
        version = refs.describe(config.frontend_mirror, sha)
        build = cache / sha
        built = not build.is_dir()
        if built:
            if on_build is not None:
                on_build(sha, version)
            _build(config.frontend_mirror, sha, build)
        # its last use, which pruning goes by
        os.utime(build)
        prune(cache, KEPT_BUILDS, config.broker.keep_ttl_s)
    return Frontend(ref, sha, version, build / PACKAGE), built


def prune(cache: Path, keep: int, min_age_s: float) -> list[str]:
    """Remove all but the `keep` builds used last, and what failed builds left; return the shas.

    A build used within `min_age_s` stays, as a run may still serve it. Call it under the lock.
    """
    builds = sorted(
        (path for path in cache.iterdir() if path.is_dir() and not path.name.startswith(".")),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    cutoff = time.time() - min_age_s
    removed = [path for path in builds[keep:] if path.stat().st_mtime < cutoff]
    # under the lock no build is publishing, so a staged one is what an interrupted build left
    for path in [*removed, *cache.glob(".build-*")]:
        shutil.rmtree(path)
    return [path.name for path in removed]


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


def _build(mirror: Path, sha: str, target: Path) -> None:
    """Build the frontend at `sha` in a workspace of its own and publish its package at `target`."""
    with tempfile.TemporaryDirectory(prefix="lab-frontend-", dir=WORK_DIR) as work:
        workspace = Path(work)
        src = workspace / "src"
        _export(mirror, sha, src)
        script = json.loads((src / "package.json").read_text())["scripts"]["build"]
        result = _run_build(workspace, script, sha)
        if result.returncode != 0:
            tail = "\n".join(result.stdout.splitlines()[-ERROR_LINES:])
            msg = f"frontend build of {sha[:12]} failed with exit {result.returncode}:\n{tail}"
            raise RuntimeError(msg)
        if not (src / PACKAGE / "index.html").is_file():
            msg = f"frontend build of {sha[:12]} wrote no {PACKAGE}/index.html"
            raise RuntimeError(msg)
        # the workspace is on another file system, so the package is copied next to its place
        # first and then renamed into it
        staged = target.with_name(f".build-{sha}-{secrets.token_hex(3)}")
        try:
            shutil.copytree(src / PACKAGE, staged / PACKAGE)
            staged.rename(target)
        finally:
            shutil.rmtree(staged, ignore_errors=True)


def _run_build(workspace: Path, script: str, sha: str) -> subprocess.CompletedProcess[str]:
    """Run the build container on `workspace` with the ref's build `script`; return its result.

    Its output, stderr included, is the result's stdout.
    """
    name = f"lab-frontend-{sha[:12]}-{secrets.token_hex(2)}"
    command = build_command(workspace, script, name)
    try:
        return subprocess.run(
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=BUILD_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as err:
        msg = f"frontend build of {sha[:12]} still running after {BUILD_TIMEOUT_S} s, stopped"
        raise RuntimeError(msg) from err
    finally:
        # --rm removes it once it exits, but not when this process is interrupted or times out
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)


def _export(mirror: Path, sha: str, src: Path) -> None:
    """Write the tree of `sha` into `src`, without the mirror's history."""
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


@contextlib.contextmanager
def _locked(cache: Path) -> Iterator[None]:
    """Hold the lock of the frontend mirror and cache for the block."""
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
