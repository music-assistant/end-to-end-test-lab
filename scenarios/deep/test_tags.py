"""Deep area tags: the tag test set on its own."""

from __future__ import annotations

import pytest

from scenarios.checks.context import CheckContext
from scenarios.checks.tags import files_read_as_tagged

pytestmark = [pytest.mark.deep, pytest.mark.area_tags, pytest.mark.timeout(300)]


async def test_files_read_as_tagged(ctx: CheckContext) -> None:
    """Each case of the tag test set reads as tagged, and a retag and a delete are followed."""
    await files_read_as_tagged(ctx)
