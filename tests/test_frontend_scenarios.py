"""Browser test modules run in the frontend gate only, in the event loop their browser lives in."""

import ast
from pathlib import Path

import pytest

FRONTEND = Path(__file__).parent.parent / "scenarios" / "frontend"
# the markers of the runs that are not a frontend gate: smoke, music, bench and deep
OTHER_RUNS = {"smoke", "music", "bench", "on_demand", "deep"}


@pytest.mark.parametrize("path", sorted(FRONTEND.glob("test_*.py")), ids=lambda path: path.name)
def test_module_marks(path: Path) -> None:
    """A module is a gate test of the frontend area, in the session's event loop, and no other."""
    tree = ast.parse(path.read_text())
    pytestmark = next(
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "pytestmark"
    )
    assert isinstance(pytestmark, ast.List | ast.Tuple), f"{path.name}: pytestmark is not a list"
    marks = {ast.unparse(mark) for mark in pytestmark.elts}
    assert {"pytest.mark.gate", "pytest.mark.area_frontend"} <= marks, path.name
    # the browser of `page` lives in the session's event loop
    assert "pytest.mark.asyncio(loop_scope='session')" in marks, path.name
    names = {mark.removeprefix("pytest.mark.").split("(")[0] for mark in marks}
    assert not names & OTHER_RUNS, f"{path.name}: {names & OTHER_RUNS}"


def test_frontend_has_tests() -> None:
    """The area has at least its smoke flow."""
    assert (FRONTEND / "test_ui.py").is_file()
