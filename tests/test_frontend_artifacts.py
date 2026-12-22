"""What a browser test keeps: nothing when green, its files when it failed, without the token."""

import errno
import shutil
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from scenarios.frontend import artifacts

pytest_plugins = ["pytester"]

# a stand-in for the run's token
TOKEN = "run-token.0123456789abcdef"
KEPT = "browser/test_ui/test_ui_smoke"
FILES = ["console.log", "screenshot.png", "trace.zip", "video.webm"]


@pytest.fixture
def recording(tmp_path: Path) -> artifacts.Recording:
    """Return the recording of a test as its page leaves it: trace, screenshot, video, log."""
    recording = artifacts.Recording(tmp_path / "lab-browser-1", TOKEN)
    recording.video_dir.mkdir(parents=True)
    with zipfile.ZipFile(recording.trace, "w") as trace:
        trace.writestr("trace.trace", '{"type":"before"}')
        trace.writestr("resources/1.jsonl", f'{{"data":"{{\\"token\\":\\"{TOKEN}\\"}}"}}')
    recording.screenshot.write_bytes(b"png")
    recording.video = recording.video_dir / "page@1.webm"
    recording.video.write_bytes(b"webm")
    recording.console += ["1.000 log: hi", TOKEN]
    return recording


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    """Return an empty run dir."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    return run_dir


def kept_dir(run_dir: Path) -> Path:
    """Return where the smoke test keeps its files."""
    return artifacts.kept_dir(run_dir, "test_ui", "test_ui_smoke")


def holding_token(run_dir: Path) -> list[str]:
    """Return the files below `run_dir`, zip members as well, that hold the token."""
    found = []
    for path in run_dir.rglob("*"):
        if path.is_file() and zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                found += [
                    f"{path}:{name}"
                    for name in archive.namelist()
                    if TOKEN.encode() in archive.read(name)
                ]
        elif path.is_file() and TOKEN.encode() in path.read_bytes():
            found.append(str(path))
    return found


def test_green_test_keeps_nothing(recording: artifacts.Recording, run_dir: Path) -> None:
    """A green test records no property, keeps nothing and leaves no scratch directory."""
    assert artifacts.settle(recording, None, run_dir) == {}

    assert not recording.scratch.exists()
    assert list(run_dir.iterdir()) == []


def test_failed_test_keeps_its_files(recording: artifacts.Recording, run_dir: Path) -> None:
    """A failed test keeps trace, screenshot, video and console log, named by run dir path.

    Neither the trace nor the console log keeps the run's token.
    """
    kept = kept_dir(run_dir)

    settled = artifacts.settle(recording, kept, run_dir)

    assert settled == {
        "browser_trace": f"{KEPT}/trace.zip",
        "browser_screenshot": f"{KEPT}/screenshot.png",
        "browser_video": f"{KEPT}/video.webm",
        "browser_console": f"{KEPT}/console.log",
    }
    assert sorted(path.name for path in kept.iterdir()) == FILES
    assert (kept / "video.webm").read_bytes() == b"webm"
    assert (kept / "console.log").read_text() == "1.000 log: hi\n<LAB_MA_TOKEN>\n"
    with zipfile.ZipFile(kept / "trace.zip") as trace:
        assert trace.read("trace.trace") == b'{"type":"before"}'
        assert trace.read("resources/1.jsonl") == b'{"data":"{\\"token\\":\\"<LAB_MA_TOKEN>\\"}"}'
    assert holding_token(run_dir) == []
    assert not recording.scratch.exists()


def test_failed_test_names_only_what_it_kept(tmp_path: Path, run_dir: Path) -> None:
    """A test whose browser crashed before its trace, screenshot and video names its log alone."""
    recording = artifacts.Recording(tmp_path / "lab-browser-1", TOKEN)
    recording.scratch.mkdir()

    settled = artifacts.settle(recording, kept_dir(run_dir), run_dir)

    assert settled == {"browser_console": f"{KEPT}/console.log"}
    assert not recording.scratch.exists()


def test_trace_that_fails_to_mask_stays_out(
    recording: artifacts.Recording, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trace whose masking fails, half written, keeps no trace; the console log says why."""

    def mask(source: Path, target: Path, token: str) -> None:
        shutil.copyfile(source, target)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(artifacts, "mask", mask)
    kept = kept_dir(run_dir)

    settled = artifacts.settle(recording, kept, run_dir)

    assert "browser_trace" not in settled
    assert sorted(path.name for path in kept.iterdir()) == [
        "console.log",
        "screenshot.png",
        "video.webm",
    ]
    console = (kept / "console.log").read_text()
    assert "lab: no trace, masking it failed: " in console
    assert "No space left on device" in console
    assert holding_token(run_dir) == []
    assert not recording.scratch.exists()


def test_broken_trace_stays_out(recording: artifacts.Recording, run_dir: Path) -> None:
    """A trace that is no zip, the token in plain sight, never enters the run dir."""
    recording.trace.write_text(f"not a zip {TOKEN}")
    kept = kept_dir(run_dir)

    settled = artifacts.settle(recording, kept, run_dir)

    assert set(settled) == {"browser_screenshot", "browser_video", "browser_console"}
    assert "BadZipFile" in (kept / "console.log").read_text()
    assert holding_token(run_dir) == []


def test_file_that_fails_to_copy_stays_out(
    recording: artifacts.Recording, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A video the disk has no room for is not kept half; the other files are."""
    copyfile = shutil.copyfile
    video = recording.video

    def full_for_video(source: Path, target: Path) -> Path:
        copyfile(source, target)
        if source == video:
            raise OSError(errno.ENOSPC, "No space left on device")
        return target

    monkeypatch.setattr(shutil, "copyfile", full_for_video)
    kept = kept_dir(run_dir)

    settled = artifacts.settle(recording, kept, run_dir)

    assert set(settled) == {"browser_trace", "browser_screenshot", "browser_console"}
    assert sorted(path.name for path in kept.iterdir()) == [
        "console.log",
        "screenshot.png",
        "trace.zip",
    ]
    assert "lab: no video.webm: " in (kept / "console.log").read_text()


def test_console_that_fails_to_copy_stays_out(
    recording: artifacts.Recording, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A console log the disk has no room for is not kept half; the other files are named."""
    copyfile = shutil.copyfile

    def full_for_console(source: Path, target: Path) -> Path:
        if Path(source).name == "console.log":
            Path(target).write_text("half")
            raise OSError(errno.ENOSPC, "No space left on device")
        return copyfile(source, target)

    monkeypatch.setattr(shutil, "copyfile", full_for_console)
    kept = kept_dir(run_dir)

    settled = artifacts.settle(recording, kept, run_dir)

    assert set(settled) == {"browser_trace", "browser_screenshot", "browser_video"}
    assert sorted(path.name for path in kept.iterdir()) == [
        "screenshot.png",
        "trace.zip",
        "video.webm",
    ]


def test_interrupted_settle_leaves_no_raw_trace(
    recording: artifacts.Recording, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt while the trace is masked removes the scratch directory with the raw trace."""

    def mask(source: Path, target: Path, token: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(artifacts, "mask", mask)

    with pytest.raises(KeyboardInterrupt):
        artifacts.settle(recording, kept_dir(run_dir), run_dir)

    assert not recording.scratch.exists()
    assert holding_token(run_dir) == []


@pytest.mark.parametrize(
    ("test", "name"),
    [
        ("test_ui_smoke", "test_ui_smoke"),
        ("test_ui[lab-slim-1]", "test_ui_lab-slim-1"),
        ("test_ui[a/b c]", "test_ui_a_b_c"),
    ],
)
def test_kept_dir(test: str, name: str) -> None:
    """A test keeps its files in a directory of its own name in its module's, a safe name."""
    assert artifacts.kept_dir(Path("/run"), "test_ui", test) == Path("/run/browser/test_ui") / name


# a test session with the frontend conftest's hook and a stand-in for `page`'s recording
CONFTEST = """
import zipfile
from pathlib import Path

import pytest

from scenarios.frontend import artifacts

RUN_DIR = Path({run_dir!r})
SCRATCH = Path({scratch!r})
TOKEN = {token!r}


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item):
    report = yield
    artifacts.finish(item, report, RUN_DIR)
    return report


@pytest.fixture
def recorded(request):
    recording = artifacts.Recording(SCRATCH / request.node.name, TOKEN)
    recording.scratch.mkdir(parents=True)
    with zipfile.ZipFile(recording.trace, "w") as trace:
        trace.writestr("resources/1.jsonl", TOKEN)
    recording.screenshot.write_bytes(b"png")
    recording.console.append("1.000 log: hi")
    request.node.stash[artifacts.RECORDING] = recording


@pytest.fixture
def breaks_at_teardown():
    yield
    raise RuntimeError("the client's teardown broke")
"""

TESTS = """
def test_green(recorded):
    pass


def test_failed(recorded):
    assert False


def test_teardown_fails(recorded, breaks_at_teardown):
    pass
"""


def run_session(pytester: pytest.Pytester, run_dir: Path, *args: str) -> pytest.RunResult:
    """Run the stand-in session on `run_dir`, its scratch directories next to it."""
    conftest = CONFTEST.format(
        run_dir=str(run_dir), scratch=str(run_dir.with_name("scratch")), token=TOKEN
    )
    pytester.makeconftest(conftest)
    pytester.makepyfile(test_ui=TESTS)
    return pytester.runpytest("-p", "no:cacheprovider", "-p", "no:asyncio", *args)


def test_finish_settles_once_the_teardown_is_in(pytester: pytest.Pytester, tmp_path: Path) -> None:
    """A test that passed but whose fixture failed at teardown keeps its files, as a failed one.

    A green test keeps nothing, and every test's scratch directory goes.
    """
    run_dir, junit = tmp_path / "run", tmp_path / "junit.xml"
    run_dir.mkdir()

    result = run_session(pytester, run_dir, f"--junitxml={junit}")

    result.assert_outcomes(passed=2, failed=1, errors=1)
    properties = {
        case.get("name"): {prop.get("name"): prop.get("value") for prop in case.iter("property")}
        for case in ET.parse(junit).iter("testcase")
    }
    for test in ("test_failed", "test_teardown_fails"):
        kept = f"browser/test_ui/{test}"
        assert properties[test] == {
            "browser_trace": f"{kept}/trace.zip",
            "browser_screenshot": f"{kept}/screenshot.png",
            "browser_console": f"{kept}/console.log",
        }
        assert sorted(path.name for path in (run_dir / kept).iterdir()) == [
            "console.log",
            "screenshot.png",
            "trace.zip",
        ]
    assert properties["test_green"] == {}
    assert sorted(path.name for path in (run_dir / "browser/test_ui").iterdir()) == [
        "test_failed",
        "test_teardown_fails",
    ]
    assert holding_token(run_dir) == []
    assert list((tmp_path / "scratch").iterdir()) == []


def test_finish_keeps_the_outcome_when_keeping_fails(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """A run dir the files cannot go to leaves the test's own failure as it was, and says why."""
    # a file where the run dir would be
    run_dir = tmp_path / "run"
    run_dir.write_text("")

    result = run_session(pytester, run_dir, "-k", "test_failed")

    result.assert_outcomes(failed=1, deselected=2)
    result.stdout.fnmatch_lines(["*lab: browser files not kept*", "*Error(*"])
    assert list((tmp_path / "scratch").iterdir()) == []
