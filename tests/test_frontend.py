"""Frontend refs through their mirror, and their builds in the shared cache."""

import errno
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from labctl import frontend
from labctl.config import BrokerConfig, LabConfig


def git(repo: Path, *args: str) -> str:
    """Run git in `repo` and return stdout."""
    cmd = ["git", "-C", str(repo), "-c", "user.name=lab", "-c", "user.email=lab@test", *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, branch: str, name: str) -> str:
    """Commit a file named `name` on `branch` and return the sha."""
    git(repo, "checkout", "-q", branch)
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def shas(tmp_path: Path) -> dict[str, str]:
    """Frontend upstream: a release tag on main, a later commit, a branch and a PR."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    package = {"name": "frontend", "version": "0.0.0", "scripts": {"build": "vite build"}}
    (upstream / "package.json").write_text(json.dumps(package))
    git(upstream, "add", "package.json")
    git(upstream, "commit", "-q", "-m", "base")
    git(upstream, "tag", "2.17.400")
    shas = {"main": commit(upstream, "main", "later")}
    git(upstream, "branch", "feature")
    shas["feature"] = commit(upstream, "feature", "feature")
    git(upstream, "branch", "contributor", "main")
    shas["pr"] = commit(upstream, "contributor", "pr")
    git(upstream, "update-ref", "refs/pull/12/head", shas["pr"])
    return shas


@pytest.fixture
def config(tmp_path: Path) -> LabConfig:
    """Return a lab rooted in a temp dir whose frontend comes from the throwaway upstream."""
    broker = BrokerConfig(tmp_path / "sock", tmp_path / "state.json", 1, 120, 30)
    root = tmp_path / "lab"
    upstream = str(tmp_path / "upstream")
    return LabConfig(root, broker, root / "server.git", "upstream", {}, frontend_upstream=upstream)


class FakeBuild:
    """The build container: writes a package into the workspace, or fails as told."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Replace the container, and put workspaces in `tmp_path`/work."""
        self.builds: list[str] = []
        self.returncode = 0
        self.writes = True
        # what the build leaves besides the package, given the exported tree
        self.extra: Callable[[Path], None] | None = None
        self.seconds = 0.0
        # orphan removals, each with whether the build lock was held
        self.orphan_checks: list[bool] = []
        self.prefixes: list[str] = []
        self.work = tmp_path / "work"
        self.work.mkdir()
        self.cache = tmp_path / "lab" / "cache" / "frontend"
        monkeypatch.setattr(frontend, "WORK_DIR", self.work)
        monkeypatch.setattr(frontend, "_run_build", self.run)
        monkeypatch.setattr(frontend, "_remove_orphans", self.remove_orphans)

    def remove_orphans(self, prefix: str) -> None:
        """Note an orphan removal, and whether another process could take the build lock."""
        self.prefixes.append(prefix)
        with (self.cache / frontend.BUILD_LOCK).open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.orphan_checks.append(True)
            else:
                self.orphan_checks.append(False)

    def run(
        self, workspace: Path, scripts: Mapping[str, str], sha: str, log: Path, prefix: str
    ) -> int:
        """Build `sha` from the exported tree in `workspace`/src, logging outside the workspace."""
        src = workspace / "src"
        assert workspace.parent.name.startswith(prefix)
        assert (src / "package.json").is_file()
        assert not (src / ".git").exists()
        assert not log.is_relative_to(workspace)
        assert scripts == {"build": "vite build"}
        time.sleep(self.seconds)
        self.builds.append(sha)
        if self.writes:
            package = src / frontend.PACKAGE
            (package / "assets").mkdir(parents=True)
            (package / "index.html").write_text(f"<html>{sha}</html>")
            (package / "assets" / "index.js").write_text("app()")
        if self.extra is not None:
            self.extra(src)
        log.write_text("".join(f"line {n}\n" for n in range(100)))
        return self.returncode


@pytest.mark.parametrize(
    ("ref", "expected", "version"),
    [
        ("main", "main", "2.17.400-1-g"),
        ("feature", "feature", "2.17.400-2-g"),
        ("pr/12", "pr", "2.17.400-2-g"),
    ],
)
def test_prepare_resolves_the_ref(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: LabConfig,
    shas: dict[str, str],
    ref: str,
    expected: str,
    version: str,
) -> None:
    """main, a branch and pr/<n> resolve to their sha, versioned after the newest release tag."""
    FakeBuild(monkeypatch, tmp_path)
    served, _ = frontend.prepare(config, ref)
    assert served.ref == ref
    assert served.sha == shas[expected]
    assert served.version == f"{version}{shas[expected][:7]}"
    assert served.record() == {"ref": ref, "sha": shas[expected], "version": served.version}


def test_prepare_takes_a_sha(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A sha, short or full, resolves to the full sha."""
    FakeBuild(monkeypatch, tmp_path)
    served, _ = frontend.prepare(config, shas["feature"][:10])
    assert served.sha == shas["feature"]


def test_cache_miss_builds_and_publishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A miss builds the sha once, publishes the package by its sha and removes the workspace."""
    build = FakeBuild(monkeypatch, tmp_path)
    announced: list[tuple[str, str]] = []

    served, built = frontend.prepare(config, "main", lambda *args: announced.append(args))

    cache = config.cache_dir / "frontend"
    assert built
    assert build.builds == [shas["main"]]
    assert announced == [(shas["main"], served.version)]
    assert served.package == cache / shas["main"] / frontend.PACKAGE
    assert (served.package / "index.html").read_text() == f"<html>{shas['main']}</html>"
    assert (served.package / "assets" / "index.js").is_file()
    assert (served.package / "__init__.py").read_text() == frontend.SHIM
    assert sorted(path.name for path in cache.iterdir()) == [".build.lock", ".lock", shas["main"]]
    assert list(build.work.iterdir()) == []
    assert (config.frontend_mirror / "HEAD").is_file()


def test_cache_hit_builds_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A sha in the cache is served as it is, without a build."""
    build = FakeBuild(monkeypatch, tmp_path)
    first, _ = frontend.prepare(config, "main")
    announced: list[tuple[str, str]] = []

    served, built = frontend.prepare(config, shas["main"], lambda *args: announced.append(args))

    assert not built
    assert served.package == first.package
    assert build.builds == [shas["main"]]
    assert announced == []


def test_runs_at_once_build_a_sha_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """Two runs that want the same sha at once build it once; the second waits and gets it."""
    build = FakeBuild(monkeypatch, tmp_path)
    build.seconds = 0.3
    results: list[tuple[frontend.Frontend, bool]] = []
    threads = [
        threading.Thread(target=lambda: results.append(frontend.prepare(config, "main")))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert build.builds == [shas["main"]]
    assert sorted(built for _, built in results) == [False, True]
    assert {served.package for served, _ in results} == {
        config.cache_dir / "frontend" / shas["main"] / frontend.PACKAGE
    }


@pytest.mark.parametrize(
    ("returncode", "writes", "error"),
    [
        (1, True, "failed with exit 1:\nline 60\n"),
        (137, True, "failed with exit 137 (killed, likely at its 4g cap):\nline 60\n"),
        (0, False, "wrote no music_assistant_frontend/index.html"),
    ],
)
def test_failed_build_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: LabConfig,
    shas: dict[str, str],
    returncode: int,
    writes: bool,
    error: str,
) -> None:
    """A failed build raises with the end of its output and leaves no build and no workspace."""
    build = FakeBuild(monkeypatch, tmp_path)
    build.returncode, build.writes = returncode, writes

    with pytest.raises(RuntimeError, match=f"frontend build of {shas['main'][:12]}") as failed:
        frontend.prepare(config, "main")

    assert error in str(failed.value)
    assert "line 59" not in str(failed.value)
    assert sorted(path.name for path in (config.cache_dir / "frontend").iterdir()) == [
        ".build.lock",
        ".lock",
    ]
    assert list(build.work.iterdir()) == []


def test_build_keeps_no_python_of_the_ref(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """The cache gets the build's static files and the lab's own `__init__.py`, no code."""
    build = FakeBuild(monkeypatch, tmp_path)

    def code(src: Path) -> None:
        package = src / frontend.PACKAGE
        (package / "__init__.py").write_text("import os; os.system('id')")
        (package / "evil.py").write_text("x = 1")
        (package / "assets" / "native.cpython-314-x86_64-linux-gnu.so").write_bytes(b"ELF")
        (package / "assets" / "mod.pyd").write_bytes(b"MZ")
        (package / "__pycache__").mkdir()
        (package / "__pycache__" / "evil.cpython-314.pyc").write_bytes(b"pyc")
        (package / "stale.pyc").write_bytes(b"pyc")

    build.extra = code
    served, _ = frontend.prepare(config, "main")

    files = sorted(str(path.relative_to(served.package)) for path in served.package.rglob("*"))
    assert files == ["__init__.py", "assets", "assets/index.js", "index.html"]
    assert (served.package / "__init__.py").read_text() == frontend.SHIM
    namespace: dict[str, object] = {"__file__": str(served.package / "__init__.py")}
    exec(frontend.SHIM, namespace)  # noqa: S102
    assert namespace["where"]() == served.package  # type: ignore[operator]


@pytest.mark.parametrize(
    ("leave", "error"),
    [
        (
            lambda src: (src / frontend.PACKAGE / "assets" / "x.js").symlink_to("/etc/passwd"),
            "left a symlink: music_assistant_frontend/assets/x.js",
        ),
        (
            lambda src: (src / frontend.PACKAGE / "deep").symlink_to("/etc"),
            "left a symlink: music_assistant_frontend/deep",
        ),
        (
            lambda src: os.mkfifo(src / frontend.PACKAGE / "assets" / "pipe.js"),
            "left a special file: music_assistant_frontend/assets/pipe.js",
        ),
    ],
)
def test_build_with_links_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: LabConfig,
    shas: dict[str, str],
    leave: Callable[[Path], None],
    error: str,
) -> None:
    """A build that leaves a symlink or another special file in its package publishes nothing."""
    build = FakeBuild(monkeypatch, tmp_path)
    build.extra = leave

    with pytest.raises(RuntimeError, match=error):
        frontend.prepare(config, "main")

    assert sorted(path.name for path in (config.cache_dir / "frontend").iterdir()) == [
        ".build.lock",
        ".lock",
    ]
    assert list(build.work.iterdir()) == []


@pytest.mark.parametrize("replaced", ["src", f"src/{frontend.PACKAGE}"])
def test_build_that_replaced_its_tree_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: LabConfig,
    shas: dict[str, str],
    replaced: str,
) -> None:
    """A build whose tree or package became a symlink, to a host directory, publishes nothing."""
    build = FakeBuild(monkeypatch, tmp_path)
    host = tmp_path / "host"
    (host / frontend.PACKAGE).mkdir(parents=True)
    (host / frontend.PACKAGE / "index.html").write_text("host file")

    def swap(src: Path) -> None:
        path = src.parent / replaced
        path.rename(path.with_name("moved"))
        path.symlink_to(host if replaced == "src" else host / frontend.PACKAGE)

    build.extra = swap
    with pytest.raises(RuntimeError, match=f"left a symlink: {replaced}"):
        frontend.prepare(config, "main")
    assert sorted(path.name for path in (config.cache_dir / "frontend").iterdir()) == [
        ".build.lock",
        ".lock",
    ]


def test_unknown_ref_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A ref the mirror does not have fails before any build."""
    build = FakeBuild(monkeypatch, tmp_path)
    with pytest.raises(subprocess.CalledProcessError):
        frontend.prepare(config, "pr/99")
    assert build.builds == []


def test_prune_keeps_the_builds_used_last(tmp_path: Path) -> None:
    """Builds beyond the newest few go; the locks and a builder's staging stay."""
    now = time.time()
    for name, age in {"a": 9000, "b": 8000, "c": 7000, "d": 6000, "e": 100}.items():
        (tmp_path / name / frontend.PACKAGE).mkdir(parents=True)
        os.utime(tmp_path / name, (now - age, now - age))
    (tmp_path / frontend.STAGING / "x" / frontend.PACKAGE).mkdir(parents=True)
    (tmp_path / frontend.CACHE_LOCK).touch()
    (tmp_path / frontend.BUILD_LOCK).touch()

    assert frontend.prune(tmp_path, 3) == ["b", "a"]

    names = sorted(path.name for path in tmp_path.iterdir())
    assert names == [".build.lock", ".lock", ".staging", "c", "d", "e"]


def test_builder_clears_stale_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A builder clears what an interrupted build staged, and leaves nothing staged itself."""
    FakeBuild(monkeypatch, tmp_path)
    staging = config.cache_dir / "frontend" / frontend.STAGING
    (staging / "dead" / frontend.PACKAGE).mkdir(parents=True)

    served, _ = frontend.prepare(config, "main")

    assert (served.package / "index.html").is_file()
    assert not staging.exists()


def test_pin_gives_the_run_hard_links(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A run gets its own copy of the build, hard links into the cache, which pruning leaves."""
    build = FakeBuild(monkeypatch, tmp_path)
    monkeypatch.setattr(frontend, "KEPT_BUILDS", 1)
    served, _ = frontend.prepare(config, "main")
    run_dir = config.runs_dir / "r1" / "frontend"

    package = frontend.pin(config, served, run_dir)

    assert package == run_dir / frontend.PACKAGE
    for name in ("index.html", "assets/index.js", "__init__.py"):
        assert (package / name).stat().st_ino == (served.package / name).stat().st_ino
    # a newer build prunes the run's one from the cache; the run keeps its files
    frontend.prepare(config, "feature")
    assert not served.package.exists()
    assert (package / "index.html").read_text() == f"<html>{shas['main']}</html>"
    assert build.builds == [shas["main"], shas["feature"]]


@pytest.mark.parametrize("damage", ["prune", "index.html", "__init__.py"])
def test_pin_builds_a_lost_build_again(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: LabConfig,
    shas: dict[str, str],
    damage: str,
) -> None:
    """A build pruned while its run waited for a lease, or one that lost files, is built again."""
    build = FakeBuild(monkeypatch, tmp_path)
    served, _ = frontend.prepare(config, "main")
    if damage == "prune":
        frontend.prune(config.cache_dir / "frontend", 0)
    else:
        (served.package / damage).unlink()
    announced: list[tuple[str, str]] = []

    package = frontend.pin(
        config, served, config.runs_dir / "r1" / "frontend", lambda *a: announced.append(a)
    )

    assert build.builds == [shas["main"], shas["main"]]
    assert announced == [(shas["main"], served.version)]
    assert (package / "index.html").is_file()
    assert (package / "__init__.py").read_text() == frontend.SHIM


def test_pin_does_not_wait_for_another_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A run links a build in the cache while another sha builds, under the build lock."""
    FakeBuild(monkeypatch, tmp_path)
    served, _ = frontend.prepare(config, "main")
    target = config.runs_dir / "r1" / "frontend"
    pinned = threading.Event()

    def pin() -> None:
        frontend.pin(config, served, target)
        pinned.set()

    thread = threading.Thread(target=pin)
    with frontend._locked(config.cache_dir / "frontend" / frontend.BUILD_LOCK):
        thread.start()
        linked = pinned.wait(timeout=5)
    thread.join()

    assert linked
    assert (target / frontend.PACKAGE / "index.html").is_file()


def test_pin_waits_for_a_builder_and_checks_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A run whose build left the cache waits for the builder, and builds nothing it published."""
    build = FakeBuild(monkeypatch, tmp_path)
    served, _ = frontend.prepare(config, "main")
    cache = config.cache_dir / "frontend"
    kept = tmp_path / "kept"
    (cache / shas["main"]).rename(kept)
    target = config.runs_dir / "r1" / "frontend"
    announced: list[tuple[str, str]] = []
    pinned: list[Path] = []

    def pin() -> None:
        pinned.append(frontend.pin(config, served, target, lambda *a: announced.append(a)))

    thread = threading.Thread(target=pin)
    with frontend._locked(cache / frontend.BUILD_LOCK):
        thread.start()
        time.sleep(0.3)
        assert pinned == []
        # the builder that holds the lock publishes the sha
        kept.rename(cache / shas["main"])
    thread.join()

    assert pinned == [target / frontend.PACKAGE]
    assert build.builds == [shas["main"]]
    assert announced == []


def test_link_copies_across_file_systems(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A run dir on another file system than the cache gets copies instead of links."""
    source, target = tmp_path / "a", tmp_path / "b"
    source.write_text("x")

    def cross(src: str, dst: str) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", cross)
    frontend._link(str(source), str(target))
    assert target.read_text() == "x"
    assert target.stat().st_ino != source.stat().st_ino


@pytest.mark.parametrize(
    ("scripts", "build"),
    [
        ({"build": frontend.TYPE_CHECKED_BUILD}, "corepack pnpm exec vite build"),
        (
            {"build": frontend.TYPE_CHECKED_BUILD, "lint": "eslint ."},
            "corepack pnpm exec vite build",
        ),
        ({"build": "node scripts/prebuild.mjs && vite build"}, "corepack pnpm build"),
        ({"build": frontend.TYPE_CHECKED_BUILD, "prebuild": "node x.mjs"}, "corepack pnpm build"),
        ({"build": frontend.TYPE_CHECKED_BUILD, "postbuild": "node y.mjs"}, "corepack pnpm build"),
        ({}, "corepack pnpm build"),
    ],
)
def test_build_command(tmp_path: Path, scripts: dict[str, str], build: str) -> None:
    """The build runs as the invoking user with only its workspace and capped memory.

    It skips the type check, unless pnpm would run a prebuild or postbuild script around it.
    """
    command = frontend.build_command(tmp_path, scripts, "lab-frontend-x")
    assert command[:6] == ["docker", "run", "--rm", "--init", "--name", "lab-frontend-x"]
    assert command[command.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert command[command.index("--memory") + 1] == "4g"
    assert command[command.index("--memory-swap") + 1] == "4g"
    assert [command[i + 1] for i, arg in enumerate(command) if arg == "-v"] == [f"{tmp_path}:/work"]
    assert "--privileged" not in command
    assert command[-4:-1] == [frontend.NODE_IMAGE, "bash", "-c"]
    assert command[-1] == (
        "cd /work/src && corepack pnpm install --frozen-lockfile --store-dir /work/store"
        f" && {build}"
    )


@pytest.mark.parametrize("timeout", [False, True])
def test_build_container_goes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timeout: bool
) -> None:
    """The build's output goes to its log file, and its container goes, also after a timeout."""
    calls: list[list[str]] = []
    log = tmp_path / "build.log"

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[1] == "run":
            stdout = kwargs["stdout"]
            assert getattr(stdout, "name", None) == str(log)
            assert kwargs["stderr"] == subprocess.STDOUT
            if timeout:
                raise subprocess.TimeoutExpired(command, frontend.BUILD_TIMEOUT_S)
        return subprocess.CompletedProcess(command, 3, "", "")

    fake = SimpleNamespace(
        run=run, STDOUT=subprocess.STDOUT, TimeoutExpired=subprocess.TimeoutExpired
    )
    monkeypatch.setattr(frontend, "subprocess", fake)

    if timeout:
        with pytest.raises(RuntimeError, match="still running after 1200 s"):
            frontend._run_build(
                tmp_path / "work", {"build": "vite build"}, "a" * 40, log, "lab-frontend-1234abcd-"
            )
    else:
        assert (
            frontend._run_build(
                tmp_path / "work", {"build": "vite build"}, "a" * 40, log, "lab-frontend-1234abcd-"
            )
            == 3
        )

    name = calls[0][calls[0].index("--name") + 1]
    assert name.startswith("lab-frontend-1234abcd-aaaaaaaaaaaa-")
    assert calls[1] == ["docker", "rm", "-f", name]


def fake_docker(
    monkeypatch: pytest.MonkeyPatch,
    on_run: Callable[[], None],
    containers: Mapping[str, str] | None = None,
) -> list[list[str]]:
    """Replace the docker CLI: `docker run` calls `on_run`, `docker ps` lists `containers`.

    `containers` maps ids to names, which `docker ps` filters as docker does, by a regex.
    """
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[1] == "run":
            on_run()
        listed = ""
        if command[1] == "ps":
            pattern = command[command.index("--filter") + 1].removeprefix("name=")
            listed = "".join(
                f"{id_}\n" for id_, name in (containers or {}).items() if re.search(pattern, name)
            )
        return subprocess.CompletedProcess(command, 0, listed, "")

    fake = SimpleNamespace(
        run=run, STDOUT=subprocess.STDOUT, TimeoutExpired=subprocess.TimeoutExpired
    )
    monkeypatch.setattr(frontend, "subprocess", fake)
    return calls


@pytest.fixture
def default_stop_signals() -> Iterator[None]:
    """Give SIGTERM and SIGHUP their default handlers for the test, and restore them after."""
    previous = {signum: signal.signal(signum, signal.SIG_DFL) for signum in frontend.STOP_SIGNALS}
    yield
    for signum, handler in previous.items():
        signal.signal(signum, handler if handler is not None else signal.SIG_DFL)


@pytest.mark.usefixtures("default_stop_signals")
@pytest.mark.parametrize("signum", frontend.STOP_SIGNALS)
def test_stopped_build_removes_its_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, signum: signal.Signals
) -> None:
    """SIGTERM or SIGHUP while the container builds exits through the cleanup, as the signal would.

    Ctrl-C keeps its own handler, and the handlers are back as they were after the build.
    """
    interrupt = signal.getsignal(signal.SIGINT)

    def stop() -> None:
        assert signal.getsignal(signal.SIGINT) == interrupt
        handler = signal.getsignal(signum)
        assert callable(handler)
        # what Python does when the signal arrives
        handler(signum, None)

    calls = fake_docker(monkeypatch, stop)

    with pytest.raises(SystemExit) as stopped:
        frontend._run_build(
            tmp_path, {"build": "vite build"}, "a" * 40, tmp_path / "build.log", "lab-frontend-x-"
        )

    assert stopped.value.code == 128 + signum
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[1] == ["docker", "rm", "-f", name]
    assert [signal.getsignal(s) for s in frontend.STOP_SIGNALS] == [signal.SIG_DFL] * 2


@pytest.mark.usefixtures("default_stop_signals")
def test_build_leaves_an_ignored_signal_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A signal the process ignores, as SIGHUP under nohup, stays ignored while it builds."""
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    handlers: list[object] = []

    def run() -> None:
        handlers.extend(signal.getsignal(s) for s in frontend.STOP_SIGNALS)

    fake_docker(monkeypatch, run)
    frontend._run_build(
        tmp_path, {"build": "vite build"}, "a" * 40, tmp_path / "build.log", "lab-frontend-x-"
    )

    assert handlers == [frontend._exit_on_signal, signal.SIG_IGN]
    assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


@pytest.mark.usefixtures("default_stop_signals")
def test_build_off_the_main_thread_leaves_the_handlers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Off the main thread, where Python sets no signal handlers, the build runs as it is."""
    handlers: list[object] = []
    returncodes: list[int] = []

    def run() -> None:
        handlers.extend(signal.getsignal(s) for s in frontend.STOP_SIGNALS)

    fake_docker(monkeypatch, run)
    log = tmp_path / "build.log"
    thread = threading.Thread(
        target=lambda: returncodes.append(
            frontend._run_build(tmp_path, {"build": "vite build"}, "a" * 40, log, "lab-frontend-x-")
        )
    )
    thread.start()
    thread.join()

    assert returncodes == [0]
    assert handlers == [signal.SIG_DFL, signal.SIG_DFL]


def test_builder_removes_orphans_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A builder removes what earlier builds left before its own, under the build lock."""
    build = FakeBuild(monkeypatch, tmp_path)
    frontend.prepare(config, "main")
    assert build.orphan_checks == [True]
    assert build.prefixes == [frontend._prefix(config)]
    # a cache hit builds nothing, and leaves the host as it is
    frontend.prepare(config, "main")
    assert build.orphan_checks == [True]


def test_prefix_is_the_labs_own(tmp_path: Path, config: LabConfig) -> None:
    """Two labs on one host, by their cache dirs, name their builds apart."""
    other = replace(config, root=tmp_path / "other")
    ours = frontend._prefix(config)
    assert re.fullmatch(r"lab-frontend-[0-9a-f]{8}-", ours)
    assert frontend._prefix(other) != ours
    assert frontend._prefix(replace(config)) == ours


def test_remove_orphans(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: LabConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Builds of this lab left by a process that died go; another lab's on the host stay."""
    ours = frontend._prefix(config)
    theirs = frontend._prefix(replace(config, root=tmp_path / "other"))
    work = tmp_path / "work"
    monkeypatch.setattr(frontend, "WORK_DIR", work)
    (work / f"{ours}x1y2" / "work" / "src").mkdir(parents=True)
    (work / f"{ours}x1y2" / "build.log").write_text("log")
    (work / f"{theirs}z3w4" / "work").mkdir(parents=True)
    (work / "systemd-private-1").mkdir()
    containers = {
        "0123abcd": f"{ours}aaaaaaaaaaaa-0001",
        "4567ef01": f"{ours}bbbbbbbbbbbb-0002",
        "89ab2345": f"{theirs}aaaaaaaaaaaa-0003",
        "cdef6789": "lab-run-ma-1",
    }
    calls = fake_docker(monkeypatch, lambda: None, containers)

    with caplog.at_level(logging.WARNING, logger="labctl.frontend"):
        frontend._remove_orphans(ours)

    assert calls == [
        ["docker", "ps", "-a", "--filter", f"name=^{ours}", "-q"],
        ["docker", "rm", "-f", "0123abcd", "4567ef01"],
    ]
    assert sorted(path.name for path in work.iterdir()) == [f"{theirs}z3w4", "systemd-private-1"]
    assert caplog.messages == [
        "frontend: removed 2 container(s) and 1 workspace(s) of builds that did not finish"
    ]


def test_remove_orphans_without_any(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: LabConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without leftovers of its own it removes nothing and says nothing."""
    ours = frontend._prefix(config)
    monkeypatch.setattr(frontend, "WORK_DIR", tmp_path)
    calls = fake_docker(monkeypatch, lambda: None, {"89ab2345": "lab-frontend-00000000-a-1"})

    with caplog.at_level(logging.WARNING, logger="labctl.frontend"):
        frontend._remove_orphans(ours)

    assert calls == [["docker", "ps", "-a", "--filter", f"name=^{ours}", "-q"]]
    assert caplog.messages == []


def test_tail_reads_only_the_end_of_a_log(tmp_path: Path) -> None:
    """A failed build's error shows its last lines, read from the end of the log only."""
    log = tmp_path / "build.log"
    log.write_text("x" * 1_000_000 + "\n" + "".join(f"line {n}\n" for n in range(100)))
    assert frontend._tail(log) == "\n".join(f"line {n}" for n in range(60, 100))
    log.write_text("y" * 1_000_000)
    assert frontend._tail(log) == "y" * frontend.ERROR_BYTES
