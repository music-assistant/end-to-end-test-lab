"""Shared test setup."""

import os

import pytest


@pytest.fixture(autouse=True)
def outside_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the addresses a session container's environment gives labctl."""
    for key in list(os.environ):
        if key == "LAB_HOST" or key.startswith(("LAB_HW_", "LAB_HAOS_")):
            monkeypatch.delenv(key)
