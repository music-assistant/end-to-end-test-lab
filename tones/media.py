"""Generate the media library described in media.json: tones tagged like real releases."""

from __future__ import annotations

import argparse
import dataclasses
from pathlib import Path

from mutagen.flac import FLAC

from labctl.analyze import Manifest
from labctl.config import media_version
from labctl.media_library import (
    AUDIOBOOKS_DIR,
    MUSIC_DIR,
    MediaAlbum,
    MediaLibrary,
    MediaTrack,
)
from tones.generate import MANIFEST, encode, publish, synthesize

MEDIA = Path(__file__).with_name("media.json")


def main() -> None:
    """Command line entry point: `python -m tones.media --out <dir>`."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="library root directory")
    out = parser.parse_args().out
    if generate(out):
        library = MediaLibrary.load(MEDIA)
        files = len(library.tracks) + len(library.audiobook.tracks)
        print(f"generated {files} files in {out}")
    else:
        print(f"{out} is up to date")


def generate(out: Path) -> bool:
    """Write every file of the media library under out; return False when out already holds it.

    As with the tone library, several callers may generate it side by side.
    """

    def write(build: Path) -> None:
        manifest = Manifest.load(MANIFEST)
        tones = {tone.id: tone for tone in manifest.tracks}
        library = MediaLibrary.load(MEDIA)
        directories = {album: MUSIC_DIR for album in library.albums}
        directories[library.audiobook] = AUDIOBOOKS_DIR
        for album, directory in directories.items():
            for track in album.tracks:
                dest = build / directory / album.path(track)
                dest.parent.mkdir(parents=True, exist_ok=True)
                tone = dataclasses.replace(tones[track.tone], duration_s=track.duration_s)
                encode(synthesize(tone, manifest.chirp, tone.rate_hz), tone, dest)
                _tag(dest, album, track)

    return publish(out, media_version(MEDIA.parents[1]), write)


def _tag(path: Path, album: MediaAlbum, track: MediaTrack) -> None:
    """Replace a file's tags with those MusicBrainz Picard would write."""
    tags: dict[str, str | list[str] | None] = {
        "title": track.title,
        "artist": track.artist,
        "album": album.title,
        "albumartist": album.artist,
        "date": album.date,
        "tracknumber": str(track.number),
        "discnumber": str(track.disc),
        "disctotal": str(max(t.disc for t in album.tracks)),
        "musicbrainz_albumid": album.release_id,
        "musicbrainz_releasegroupid": album.release_group_id,
        "musicbrainz_albumartistid": list(album.artist_ids),
        "musicbrainz_artistid": list(track.artist_ids),
        # Picard's name for the recording id
        "musicbrainz_trackid": track.recording_id,
        "musicbrainz_releasetrackid": track.track_id,
    }
    audio = FLAC(path)
    audio.delete()
    audio.update({key: value for key, value in tags.items() if value})
    audio.save()


if __name__ == "__main__":
    main()
