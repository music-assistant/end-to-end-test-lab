"""The tag test set's data: every case names files it writes itself, in formats the writer knows."""

import re
from pathlib import PurePosixPath

from scenarios.checks.tag_files import ENCODERS
from scenarios.checks.tag_set import CASES, CHANGES, CUE_TRACK, Audio, Text

# steps of the check that are no case
CHECK_STEPS = {"source_synced", "changes_synced", "source_removed"}
ISSUE = re.compile(r"d?#\d+")
CUE_SHEET = ".cue"


def test_names_are_unique_steps() -> None:
    """Every case and change is a step of its own."""
    names = [case.name for case in CASES] + [change.name for change in CHANGES]
    assert len(names) == len(set(names))
    assert not CHECK_STEPS & set(names)


def test_issue_refs() -> None:
    """Issues are support issues `#NNNN` or discussions `d#NNNN`."""
    issues = [issue for case in CASES for issue in case.issues]
    issues += [issue for change in CHANGES for issue in change.issues]
    assert all(ISSUE.fullmatch(issue) for issue in issues), issues


def test_every_file_is_written_once() -> None:
    """No two cases or changes write the same file, and a changed file is one of its own."""
    paths = [file.path for case in CASES for file in case.files]
    paths += [file.path for change in CHANGES for file in change.files]
    assert len(paths) == len(set(paths))
    for change in CHANGES:
        own = {file.path for file in change.files}
        assert {file.path for file in change.write} | set(change.delete) <= own, change.name


def test_audio_formats_are_known() -> None:
    """Every audio file has an extension the writer encodes, in any case; text is a CUE sheet."""
    files = [file for case in CASES for file in case.files]
    files += [file for change in CHANGES for file in (*change.files, *change.write)]
    for file in files:
        suffix = PurePosixPath(file.path).suffix
        if isinstance(file, Text):
            assert suffix == CUE_SHEET, file.path
        else:
            assert isinstance(file, Audio)
            assert suffix.lower() in ENCODERS, file.path


def test_expected_tracks_are_of_the_case() -> None:
    """A case expects, or expects absent, only its own files and the tracks of its CUE sheets."""
    for case in CASES:
        own = {file.path for file in case.files}
        for sheet in (file for file in case.files if isinstance(file, Text)):
            own |= {
                CUE_TRACK.format(sheet.path, number)
                for number in range(1, sheet.text.count("TRACK") + 1)
            }
        expected = {expect.path for expect in case.expect} | set(case.absent)
        assert expected <= own, case.name
    for change in CHANGES:
        own = {file.path for file in change.files}
        assert {expect.path for expect in change.expect} | set(change.absent) <= own, change.name
