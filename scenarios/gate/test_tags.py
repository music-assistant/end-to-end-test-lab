"""Gate area tags: generated files with the tag shapes users have read as tagged."""

from __future__ import annotations

import time

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.tags import files_read_as_tagged

pytestmark = [pytest.mark.gate, pytest.mark.area_tags, pytest.mark.timeout(300)]


async def test_tags(ctx: CheckContext) -> None:
    """Each case of the tag test set reads as tagged, and a retag and a delete are followed."""
    started = time.time()
    await files_read_as_tagged(ctx)
    ctx.record_property("journey_s", round(time.time() - started, 1))
