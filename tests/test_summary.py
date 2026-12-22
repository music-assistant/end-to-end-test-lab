"""Readable run outcome from summary.json and JUnit."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from labctl.summary import format_run, format_runs

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="4">
<testcase classname="scenarios.gate.test_queue" name="test_queue[slim-1]">
<properties><property name="area" value="queue"/><property name="checkpoint" value="play"/>
<property name="checkpoint" value="next"/><property name="issues" value="6860"/></properties>
<failure/></testcase>
<testcase classname="scenarios.gate.test_queue" name="test_queue[dlna-1]">
<properties><property name="area" value="queue"/><property name="checkpoint" value="play"/>
<property name="failed_checkpoint" value="seek"/><property name="failed_issues" value="6752"/>
</properties><error/></testcase>
<testcase classname="scenarios.gate.test_queue" name="test_queue[snap-1]">
<properties><property name="area" value="queue"/></properties></testcase>
<testcase classname="scenarios.smoke.test_smoke" name="test_smoke[slim-1]"><skipped/></testcase>
</testsuite></testsuites>
"""

AIRPLAY = "/src/scenarios/gate/test_player_kind.py::test_player_airplay[airplay-1]"
DLNA = "/src/scenarios/gate/test_player_kind.py::test_player_dlna[dlna-1]"
# one test that hit a known red, one whose listed step passed
KNOWN_JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="2">
<testcase classname="scenarios.gate.test_player_kind" name="test_player_airplay[airplay-1]">
<properties><property name="area" value="players"/>
<property name="known_red" value="next.heard"/><property name="known_red_note" value="libraop#60"/>
<property name="known_red_error" value="heard at 3.4 s"/></properties>
<skipped type="pytest.xfail" message="known red next.heard: libraop#60"/></testcase>
<testcase classname="scenarios.gate.test_player_kind" name="test_player_dlna[dlna-1]">
<properties><property name="area" value="players"/>
<property name="known_red_passed" value="next.heard"/></properties></testcase>
</testsuite></testsuites>
"""


def summary(exit_code: int | None, **extra: Any) -> dict[str, Any]:
    """Return a summary.json dict of run r1."""
    return {
        "run_id": "r1",
        "ref": "pr/7244",
        "sha": "0123456789abcdef",
        "duration_s": 61.4,
        "exit_code": exit_code,
        **extra,
    }


def junit(tmp_path: Path) -> Path:
    """Write the synthetic JUnit file and return its path."""
    path = tmp_path / "junit.xml"
    path.write_text(JUNIT)
    return path


def test_green(tmp_path: Path) -> None:
    """A passing run is one line."""
    assert format_run(summary(0), junit(tmp_path)) == "run r1: green (4 tests, 61 s)"


def test_green_with_known_red(tmp_path: Path) -> None:
    """A green run counts its known reds and lists them, and asks to remove a step that passed."""
    path = tmp_path / "junit.xml"
    path.write_text(KNOWN_JUNIT)
    assert format_run(summary(0), path).splitlines() == [
        "run r1: green (2 tests, 61 s), 1 known red",
        f"  KNOWN {AIRPLAY}  checkpoint next.heard  heard at 3.4 s  (libraop#60)",
        f"  KNOWN RED PASSED {DLNA}  checkpoint next.heard: "
        "remove it from scenarios/known_red.toml",
    ]


def test_red_area_counts_known_red(tmp_path: Path) -> None:
    """A red run counts known reds in the area line and lists them under it."""
    path = tmp_path / "junit.xml"
    path.write_text(
        KNOWN_JUNIT.replace("</properties></testcase>", "</properties><failure/></testcase>")
    )
    assert format_run(summary(1), path).splitlines()[1:] == [
        "area players: 0/2 passed, 1 known red",
        f"  KNOWN {AIRPLAY}  checkpoint next.heard  heard at 3.4 s  (libraop#60)",
        f"  FAIL {DLNA}  checkpoint -  issues -",
        f"  KNOWN RED PASSED {DLNA}  checkpoint next.heard: "
        "remove it from scenarios/known_red.toml",
    ]


def test_failed_before_pytest(tmp_path: Path) -> None:
    """No exit code means the run never reached pytest."""
    assert format_run(summary(None), tmp_path / "junit.xml") == (
        "run r1: pr/7244 at 0123456789ab, failed before pytest, 61 s"
    )


def test_red_with_checkpoints_and_rerun(tmp_path: Path) -> None:
    """Failures list under their area with the failed or last checkpoint, then the rerun."""
    slim = "/src/scenarios/gate/test_queue.py::test_queue[slim-1]"
    dlna = "/src/scenarios/gate/test_queue.py::test_queue[dlna-1]"
    reruns = [
        {"test": slim, "first": "fail", "second": "pass"},
        {"test": dlna, "first": "fail", "second": "fail"},
    ]
    text = format_run(summary(1, rerun_run_id="r2", reruns=reruns), junit(tmp_path))
    assert text.splitlines() == [
        "run r1: pr/7244 at 0123456789ab, exit 1, 61 s",
        "area queue: 1/3 passed",
        f"  FAIL {slim}  checkpoint next  issues 6860",
        f"  FAIL {dlna}  checkpoint seek  issues 6752",
        "area -: 0/0 passed, 1 skipped",
        "rerun r2: 1 of 2 passed on rerun",
        f"  {slim}: first fail, second pass",
        f"  {dlna}: first fail, second fail",
    ]


def test_failed_browser_test_names_its_files(tmp_path: Path) -> None:
    """A failed frontend test shows in its own area, with the files it kept in the run dir."""
    kept = "browser/test_ui/test_ui_smoke"
    path = tmp_path / "junit.xml"
    path.write_text(f"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="2">
<testcase classname="scenarios.frontend.test_ui" name="test_ui_smoke">
<properties><property name="area" value="frontend"/>
<property name="failed_checkpoint" value="ui_smoke.player_bar_follows"/>
<property name="browser_trace" value="{kept}/trace.zip"/>
<property name="browser_screenshot" value="{kept}/screenshot.png"/>
<property name="browser_video" value="{kept}/video.webm"/>
<property name="browser_console" value="{kept}/console.log"/></properties><failure/></testcase>
<testcase classname="scenarios.gate.test_core" name="test_core[slim-1]">
<properties><property name="area" value="core"/></properties></testcase>
</testsuite></testsuites>
""")
    assert format_run(summary(1), path).splitlines()[1:] == [
        "area frontend: 0/1 passed",
        "  FAIL /src/scenarios/frontend/test_ui.py::test_ui_smoke"
        "  checkpoint ui_smoke.player_bar_follows  issues -",
        f"    kept trace.zip, screenshot.png, video.webm, console.log in {kept}",
        "area core: 1/1 passed",
    ]


PAIR = "/src/scenarios/frontend/test_groups.py::test_leader_leaves_playing_group[pair]"
TRIO = "/src/scenarios/frontend/test_groups.py::test_leader_leaves_playing_group[trio]"
PROBED = "move_or_join_offer measured: shown 0x, 0.0 ms in the DOM, painted in 0 frames"
# two browser tests that ran the offer probe, the second failed
PROBE_JUNIT = f"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="3">
<testcase classname="scenarios.frontend.test_groups" name="test_leader_leaves_playing_group[pair]">
<properties><property name="area" value="frontend"/>
<property name="offer_probe" value="measured"/><property name="probe" value="{PROBED}"/>
</properties></testcase>
<testcase classname="scenarios.frontend.test_groups" name="test_leader_leaves_playing_group[trio]">
<properties><property name="area" value="frontend"/>
<property name="failed_checkpoint" value="leader_leaves_playing.member_plays"/>
<property name="probe" value="move_or_join_offer not measurable: no test ids"/>
</properties><failure/></testcase>
<testcase classname="scenarios.gate.test_core" name="test_core[slim-1]">
<properties><property name="area" value="core"/></properties></testcase>
</testsuite></testsuites>
"""


def test_green_with_probe(tmp_path: Path) -> None:
    """A green run lists what each probe read, which only reports."""
    path = tmp_path / "junit.xml"
    path.write_text(PROBE_JUNIT.replace("</properties><failure/>", "</properties>"))
    assert format_run(summary(0), path).splitlines() == [
        "run r1: green (3 tests, 61 s)",
        f"  PROBE {PAIR}  {PROBED}",
        f"  PROBE {TRIO}  move_or_join_offer not measurable: no test ids",
    ]


def test_red_with_probe(tmp_path: Path) -> None:
    """A red run lists the probes' readings after the areas, of passed and failed tests."""
    path = tmp_path / "junit.xml"
    path.write_text(PROBE_JUNIT)
    assert format_run(summary(1), path).splitlines()[1:] == [
        "area frontend: 1/2 passed",
        f"  FAIL {TRIO}  checkpoint leader_leaves_playing.member_plays  issues -",
        "area core: 1/1 passed",
        f"  PROBE {PAIR}  {PROBED}",
        f"  PROBE {TRIO}  move_or_join_offer not measurable: no test ids",
    ]


def test_format_runs(tmp_path: Path) -> None:
    """Newest first within range and ref; an unfinished run and a boot failure read apart."""
    runs: dict[str, tuple[str, dict[str, Any] | None]] = {
        "20261001-080000-aaaa": ("dev", summary(0)),
        "20261028-080000-bbbb": ("dev", summary(1, rerun_run_id="20261028-081000-cccc")),
        "20261028-090000-dddd": ("dev", summary(None)),
        "20261028-100000-eeee": ("dev", None),
        "20261028-110000-ffff": ("stable", summary(0)),
    }
    for run_id, (ref, data) in runs.items():
        (tmp_path / run_id).mkdir()
        meta = {"ref": ref, "sha": "0123456789abcdef", "purpose": f"gate {ref} queue"}
        (tmp_path / run_id / "run.json").write_text(json.dumps(meta))
        if data is not None:
            (tmp_path / run_id / "summary.json").write_text(json.dumps(data))
    now = datetime(2026, 10, 29, tzinfo=UTC)
    head = "0123456789ab  gate dev queue"
    assert format_runs(tmp_path, "dev", 7, now).splitlines() == [
        f"20261028-100000-eeee  dev  {head}  exit -  -",
        f"20261028-090000-dddd  dev  {head}  exit boot-failed  61 s",
        f"20261028-080000-bbbb  dev  {head}  exit 1  61 s  rerun 20261028-081000-cccc",
    ]
    assert format_runs(tmp_path, "pr/1", 7, now) == "no runs in the last 7 days"
