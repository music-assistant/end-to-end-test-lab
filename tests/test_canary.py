"""Soloist canary: build comparison, changelog additions, stored state and the message."""

from pathlib import Path

from labctl import canary
from labctl.canary import Build, Change, Gate

VERSION_1 = "soloist 3.1.0.2 build 1790000000 (20260901) (gabc) (linux/x86_64)"
VERSION_2 = "soloist 3.1.0.3 build 1791000000 (20260913) (gdef) (linux/x86_64)"
CHANGELOG_1 = """# Changelog

## Release v3.1.0

### [fix] Start faster

Starts in half the time.
"""
CHANGELOG_2 = """# Changelog

## Release v3.2.0

### [add] Play in reverse

Use `--reverse`.

### [fix] Keep the volume

## Release v3.1.0

### [fix] Start faster

Starts in half the time.
"""
PASSED = Gate("dev", "20260913-060000-aaaa", 0, {"tests": 5, "failures": 0, "errors": 0})


def test_compare() -> None:
    """Nothing stored is the first call; only another etag is a new build."""
    stored = Build('"e1"', VERSION_1, CHANGELOG_1)
    assert canary.compare(None, '"e1"') is Change.FIRST
    assert canary.compare(stored, '"e1"') is Change.SAME
    assert canary.compare(stored, '"e2"') is Change.NEW


def test_state_round_trip(tmp_path: Path) -> None:
    """A stored build loads back unchanged; without a state file there is none."""
    path = tmp_path / canary.STATE_FILE
    assert canary.load_state(path) is None
    build = Build('"e1"', VERSION_1, CHANGELOG_1)
    canary.save_state(path, build)
    assert canary.load_state(path) == build


def test_version_and_build_date() -> None:
    """Version and build date come from the version line, which is kept whole otherwise."""
    assert Build("e", VERSION_2, "").version == "3.1.0.3"
    assert Build("e", VERSION_2, "").build_date == "2026-09-13"
    odd = Build("e", "something else", "")
    assert odd.version == "something else"
    assert odd.build_date is None


def test_changelog_additions_are_new_headings() -> None:
    """A new release lists its release and entry headings, not their text or older entries."""
    additions = canary.changelog_additions(CHANGELOG_1, CHANGELOG_2)
    assert additions == ["Release v3.2.0", "[add] Play in reverse", "[fix] Keep the volume"]


def test_changelog_additions_unchanged_and_text_only() -> None:
    """An unchanged changelog adds nothing; changed text without headings shows that text."""
    assert canary.changelog_additions(CHANGELOG_2, CHANGELOG_2) == []
    reworded = CHANGELOG_1.replace("Starts in half the time.", "Starts in a third of the time.")
    assert canary.changelog_additions(CHANGELOG_1, reworded) == ["Starts in a third of the time."]


def test_message() -> None:
    """One line per fact: build date and predecessor, changelog headings, then each gate."""
    previous = Build('"e1"', VERSION_1, CHANGELOG_1)
    build = Build('"e2"', VERSION_2, CHANGELOG_2)
    failed = Gate("stable", "20260913-061000-bbbb", 1, {"tests": 5, "failures": 2, "errors": 1})
    title, text = canary.message(build, previous, (PASSED, failed), VERSION_2)
    assert title == "New Soloist build 3.1.0.3"
    assert text.splitlines() == [
        "Built 2026-09-13, replaces 3.1.0.2.",
        "Changelog:",
        "Release v3.2.0",
        "[add] Play in reverse",
        "[fix] Keep the volume",
        "dev: passed, run 20260913-060000-aaaa",
        "stable: FAILED 3 of 5, run 20260913-061000-bbbb",
    ]


def test_message_without_news_or_install() -> None:
    """No changelog change, a set left without the build and gates that never got to pytest."""
    previous = Build('"e1"', VERSION_1, CHANGELOG_1)
    build = Build('"e2"', VERSION_2, CHANGELOG_1)
    gates = (
        Gate("dev", "20260913-060000-aaaa", 124, None),
        Gate("stable", "20260913-061000-bbbb", error="server not running after 180 s\nmore"),
    )
    title, text = canary.message(build, previous, gates, None, test=True)
    assert title == "Test: New Soloist build 3.1.0.3"
    assert text.splitlines() == [
        "Built 2026-09-13, replaces 3.1.0.2.",
        "Changelog: nothing new",
        "After the first gate the set runs no Soloist.",
        "dev: FAILED, exit 124, run 20260913-060000-aaaa",
        "stable: ERROR server not running after 180 s, run 20260913-061000-bbbb",
    ]


def test_message_caps_the_changelog() -> None:
    """Without a stored build every heading is new; the message lists the first few."""
    headings = "\n".join(f"### [fix] Entry {n}" for n in range(12))
    build = Build('"e2"', VERSION_2, headings)
    _, text = canary.message(build, None, (PASSED,), VERSION_2)
    lines = text.splitlines()
    assert lines[0] == "Built 2026-09-13."
    assert lines[2 : 2 + canary.MAX_CHANGELOG_LINES][-1] == "[fix] Entry 7"
    assert "and 4 more" in lines
