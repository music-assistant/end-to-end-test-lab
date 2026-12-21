"""Frontend refs through their mirror, and their builds in the shared cache."""

import json
import os
import subprocess
import threading
import time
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
        self.seconds = 0.0
        self.work = tmp_path / "work"
        self.work.mkdir()
        monkeypatch.setattr(frontend, "WORK_DIR", self.work)
        monkeypatch.setattr(frontend, "_run_build", self.run)

    def run(self, workspace: Path, script: str, sha: str) -> subprocess.CompletedProcess[str]:
        """Build `sha` from the exported tree in `workspace`/src."""
        assert (workspace / "src" / "package.json").is_file()
        assert not (workspace / "src" / ".git").exists()
        time.sleep(self.seconds)
        self.builds.append(sha)
        if self.writes:
            package = workspace / "src" / frontend.PACKAGE
            (package / "assets").mkdir(parents=True)
            (package / "index.html").write_text(f"<html>{sha}</html>")
            (package / "assets" / "index.js").write_text("app()")
        output = "\n".join(f"line {n}" for n in range(100))
        return subprocess.CompletedProcess([], self.returncode, output)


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
    assert sorted(path.name for path in cache.iterdir()) == [".lock", shas["main"]]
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
    assert [path.name for path in (config.cache_dir / "frontend").iterdir()] == [".lock"]
    assert list(build.work.iterdir()) == []


def test_unknown_ref_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: LabConfig, shas: dict[str, str]
) -> None:
    """A ref the mirror does not have fails before any build."""
    build = FakeBuild(monkeypatch, tmp_path)
    with pytest.raises(subprocess.CalledProcessError):
        frontend.prepare(config, "pr/99")
    assert build.builds == []


def test_prune_keeps_the_builds_used_last(tmp_path: Path) -> None:
    """Builds beyond the newest few go unless used lately; leftovers of a failed build go too."""
    now = time.time()
    used = {
        "a": now - 9000,
        "b": now - 8000,
        "c": now - 7000,
        "d": now - 6000,
        "e": now - 100,
        "f": now - 50,
    }
    for name, stamp in used.items():
        (tmp_path / name / frontend.PACKAGE).mkdir(parents=True)
        os.utime(tmp_path / name, (stamp, stamp))
    (tmp_path / ".build-x" / frontend.PACKAGE).mkdir(parents=True)
    (tmp_path / ".lock").touch()

    # f, e and d were used last; c was used within the 7500 s, b and a were not
    assert frontend.prune(tmp_path, 3, 7500) == ["b", "a"]

    assert sorted(path.name for path in tmp_path.iterdir()) == [".lock", "c", "d", "e", "f"]


@pytest.mark.parametrize(
    ("script", "build"),
    [
        (frontend.TYPE_CHECKED_BUILD, "corepack pnpm exec vite build"),
        ("node scripts/prebuild.mjs && vite build", "corepack pnpm build"),
    ],
)
def test_build_command(tmp_path: Path, script: str, build: str) -> None:
    """The build runs as the invoking user with only its workspace, and skips the type check."""
    command = frontend.build_command(tmp_path, script, "lab-frontend-x")
    assert command[:6] == ["docker", "run", "--rm", "--init", "--name", "lab-frontend-x"]
    assert command[command.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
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
    """The build container is removed after the build, also after a timeout."""
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if timeout and command[1] == "run":
            raise subprocess.TimeoutExpired(command, frontend.BUILD_TIMEOUT_S)
        return subprocess.CompletedProcess(command, 0, "", "")

    fake = SimpleNamespace(
        run=run,
        PIPE=subprocess.PIPE,
        STDOUT=subprocess.STDOUT,
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    monkeypatch.setattr(frontend, "subprocess", fake)

    if timeout:
        with pytest.raises(RuntimeError, match="still running after 1200 s"):
            frontend._run_build(tmp_path, "vite build", "a" * 40)
    else:
        frontend._run_build(tmp_path, "vite build", "a" * 40)

    name = calls[0][calls[0].index("--name") + 1]
    assert name.startswith("lab-frontend-aaaaaaaaaaaa-")
    assert calls[1] == ["docker", "rm", "-f", name]
