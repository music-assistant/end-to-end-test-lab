"""The device state the Spotify Connect check adds to a play that never started."""

from scenarios.checks.music import connect_device_state

DEVICE = {"id": "d1", "name": "lab-sendspin-1 | Music Assistant", "is_active": False}
PHONE = {"id": "p1", "name": "Phone", "is_active": True}


def test_names_device_and_active_devices() -> None:
    """A listed device reports its own flag and the devices the account plays on."""
    assert connect_device_state([DEVICE, PHONE], "d1") == (
        "the account lists the device, is_active False; active devices: ['Phone']"
    )


def test_device_missing_from_list() -> None:
    """A device the account dropped says so."""
    assert connect_device_state([], "d1") == (
        "the account no longer lists the device; active devices: none"
    )
