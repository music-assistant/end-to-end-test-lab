"""What the media library holds: the tagged tones a media server run's server scans."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MediaTrack:
    """One track of the media library, with its MusicBrainz ids unless its album has none."""

    disc: int
    number: int
    title: str
    artist: str
    # id of the tone library's track whose signal it carries
    tone: str
    duration_s: float
    recording_id: str | None = None
    # MusicBrainz id of the track on this release, not of its recording
    track_id: str | None = None
    artist_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class MediaAlbum:
    """One album of the media library, with its MusicBrainz ids if it has them."""

    title: str
    artist: str
    date: str
    tracks: tuple[MediaTrack, ...]
    release_id: str | None = None
    release_group_id: str | None = None
    artist_ids: tuple[str, ...] = ()

    def path(self, track: MediaTrack) -> str:
        """Return the file of one of its tracks, relative to the library."""
        name = f"{track.disc}-{track.number:02d} - {track.title}.flac"
        return "/".join(_file_name(part) for part in (self.artist, self.title, name))


@dataclass(frozen=True)
class MediaLibrary:
    """The media library as `tones/media.json` describes it."""

    albums: tuple[MediaAlbum, ...]

    @classmethod
    def load(cls, path: Path) -> MediaLibrary:
        """Read a media.json."""
        raw = json.loads(path.read_text())
        return cls(tuple(_album(album, raw["duration_s"]) for album in raw["albums"]))

    @property
    def tracks(self) -> tuple[MediaTrack, ...]:
        """Return the tracks of every album."""
        return tuple(track for album in self.albums for track in album.tracks)


def _album(raw: dict[str, Any], duration_s: float) -> MediaAlbum:
    """Return an album of media.json; its tracks last `duration_s` unless they say otherwise."""
    tracks = tuple(MediaTrack(**_tuples({"duration_s": duration_s, **t})) for t in raw["tracks"])
    return MediaAlbum(**{**_tuples(raw), "tracks": tracks})


def _tuples(raw: dict[str, Any]) -> dict[str, Any]:
    """Return `raw` with its lists as tuples."""
    return {key: tuple(v) if isinstance(v, list) else v for key, v in raw.items()}


def _file_name(name: str) -> str:
    """Return a name without the characters a file name cannot have everywhere."""
    return re.sub(r'[/\\:?*"<>|]', "_", name)
