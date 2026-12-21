"""The lab server image's entrypoint: which frontend the server imports."""

import subprocess
from pathlib import Path

import pytest

from labctl.config import REPO_ROOT

ENTRYPOINT = REPO_ROOT / "images" / "ma" / "entrypoint.sh"


def python_path(frontend: Path) -> subprocess.CompletedProcess[str]:
    """Run the entrypoint's PYTHONPATH choice with `frontend` as its frontend mount."""
    command = 'source "$1"; FRONTEND="$2"; set_python_path; echo "PYTHONPATH=$PYTHONPATH"'
    return subprocess.run(
        ["bash", "-c", command, "bash", ENTRYPOINT, frontend],
        capture_output=True,
        text=True,
        check=True,
    )


def test_frontend_build_goes_first(tmp_path: Path) -> None:
    """A mounted frontend build goes ahead of the checkout and the venv, and says so."""
    (tmp_path / "music_assistant_frontend").mkdir()
    assert python_path(tmp_path).stdout.splitlines() == [
        f"lab: serving the frontend build in {tmp_path}/music_assistant_frontend",
        f"PYTHONPATH={tmp_path}:/src",
    ]


@pytest.mark.parametrize("mount", ["", "missing"])
def test_pinned_frontend_without_a_build(tmp_path: Path, mount: str) -> None:
    """Without a build in the mount, or without the mount, the server imports the pinned one."""
    assert python_path(tmp_path / mount).stdout.splitlines() == ["PYTHONPATH=/src"]
