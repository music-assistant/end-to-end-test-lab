"""Deep area multi_channel: Sendspin speakers combined into one player."""

from __future__ import annotations

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.multi_channel import (
    SPEAKERS,
    STEREO,
    multi_channel_set_as_loud,
    multi_channel_set_as_loud_alone,
    multi_channel_set_plays,
)
from scenarios.conftest import LabRun

pytestmark = [pytest.mark.deep, pytest.mark.area_multi_channel, pytest.mark.timeout(300)]


@pytest.mark.roles("sendspin-1")
async def test_multi_channel_set(role: str, run: LabRun, ctx: CheckContext) -> None:
    """Every speaker of a 5.1 set plays its own channels, and alone again once it is apart."""
    _skip_without(run, *SPEAKERS)
    await multi_channel_set_plays(ctx)


@pytest.mark.roles("sendspin-1")
async def test_multi_channel_level(role: str, run: LabRun, ctx: CheckContext) -> None:
    """A surround track is as loud on a set as on a stereo speaker in one group."""
    _skip_without(run, *SPEAKERS, STEREO)
    await multi_channel_set_as_loud(ctx)


@pytest.mark.roles("sendspin-1")
async def test_multi_channel_level_alone(role: str, run: LabRun, ctx: CheckContext) -> None:
    """A surround track is as loud on a set as on a stereo speaker, each by itself."""
    _skip_without(run, *SPEAKERS, STEREO)
    await multi_channel_set_as_loud_alone(ctx)


def _skip_without(run: LabRun, *speakers: str) -> None:
    """Skip the test when the run lacks one of its speakers."""
    # a deep run narrowed by --providers can boot fewer speakers than the set has
    if missing := [speaker for speaker in speakers if speaker not in run.roles]:
        pytest.skip(f"role {', '.join(missing)} not in this run")
