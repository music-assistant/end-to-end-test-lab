"""What the receiver checks tell the AirPlay sender, and what they count as sound after a stop."""

import subprocess

from labctl.analyze import Segment
from scenarios.checks.receivers import MAX_SOUND_AFTER_STOP_S, SENDER, raop_options, sound_after

STOPPED = 1000.0


def test_sender_gets_what_the_receiver_announces() -> None:
    """Only the fields the sender knows are passed on, and only those with a value."""
    announced = {"cn": "0,1", "et": "0,4", "vs": "366.0", "pw": None, "md": "0,1,2"}
    assert raop_options(announced) == ["--et", "0,4", "--cn", "0,1", "--md", "0,1,2"]


def test_sender_script_parses() -> None:
    """The sender is valid bash; it runs in the server's container only."""
    subprocess.run(["bash", "-n", "-c", SENDER], check=True)


def test_sound_after_the_stop() -> None:
    """The player may play out what it holds; a tone that goes on, or comes back, is reported."""
    held = Segment("a1t4", STOPPED, STOPPED + MAX_SOUND_AFTER_STOP_S, -12.0)
    silence = Segment("silence", held.t1, held.t1 + 5, -200.0)
    back = Segment("a1t4", silence.t1, silence.t1 + 1, -12.0)
    assert sound_after([held, silence], STOPPED) == []
    assert sound_after([held, silence, back], STOPPED) == [back]
    goes_on = held._replace(t1=held.t1 + 0.5)
    assert sound_after([goes_on], STOPPED) == [goes_on]
