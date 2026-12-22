"""What a browser test keeps: nothing when green, its files when it failed, without the token."""

import zipfile
from pathlib import Path

import pytest

from scenarios.frontend import artifacts

# a stand-in for the run's token
TOKEN = "run-token.0123456789abcdef"
KEPT = "browser/test_ui/test_ui_smoke"


@pytest.fixture
def video_dir(tmp_path: Path) -> Path:
    """Return the directory of a test's recording, with the recording in it."""
    video_dir = tmp_path / "lab-video-1"
    video_dir.mkdir()
    (video_dir / "page@1.webm").write_bytes(b"webm")
    return video_dir


def test_green_test_keeps_nothing(tmp_path: Path, video_dir: Path) -> None:
    """A green test records no property and leaves neither its video nor a kept dir."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    settled = artifacts.settle(
        None, video_dir, video_dir / "page@1.webm", ["log: hi"], run_dir, TOKEN
    )

    assert settled == {}
    assert not video_dir.exists()
    assert list(run_dir.iterdir()) == []


def test_failed_test_keeps_its_files(tmp_path: Path, video_dir: Path) -> None:
    """A failed test keeps trace, screenshot, video and console log, named by run dir path.

    Neither the trace nor the console log keeps the run's token.
    """
    run_dir = tmp_path / "run"
    kept = artifacts.kept_dir(run_dir, "test_ui", "test_ui_smoke")
    kept.mkdir(parents=True)
    (kept / "screenshot.png").write_bytes(b"png")
    with zipfile.ZipFile(kept / "trace.zip", "w") as trace:
        trace.writestr("trace.trace", '{"type":"before"}')
        trace.writestr("resources/1.jsonl", f'{{"data":"{{\\"token\\":\\"{TOKEN}\\"}}"}}')

    settled = artifacts.settle(
        kept, video_dir, video_dir / "page@1.webm", ["1.000 log: hi", TOKEN], run_dir, TOKEN
    )

    assert settled == {
        "browser_trace": f"{KEPT}/trace.zip",
        "browser_screenshot": f"{KEPT}/screenshot.png",
        "browser_video": f"{KEPT}/video.webm",
        "browser_console": f"{KEPT}/console.log",
    }
    assert sorted(path.name for path in kept.iterdir()) == [
        "console.log",
        "screenshot.png",
        "trace.zip",
        "video.webm",
    ]
    assert (kept / "video.webm").read_bytes() == b"webm"
    assert (kept / "console.log").read_text() == "1.000 log: hi\n<LAB_MA_TOKEN>\n"
    with zipfile.ZipFile(kept / "trace.zip") as trace:
        assert trace.read("trace.trace") == b'{"type":"before"}'
        assert trace.read("resources/1.jsonl") == b'{"data":"{\\"token\\":\\"<LAB_MA_TOKEN>\\"}"}'
    assert not video_dir.exists()


def test_failed_test_names_only_what_it_kept(tmp_path: Path, video_dir: Path) -> None:
    """A test whose browser crashed before its trace, screenshot and video names its log alone."""
    run_dir = tmp_path / "run"
    kept = artifacts.kept_dir(run_dir, "test_ui", "test_ui_smoke")

    settled = artifacts.settle(kept, video_dir, None, [], run_dir, TOKEN)

    assert settled == {"browser_console": f"{KEPT}/console.log"}
    assert not video_dir.exists()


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
