"""Tag checks: the tag test set, read by a Local files source of its own."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import shutil
import time
import unicodedata
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import ExternalID, ImageType
from music_assistant_models.media_items import Album, Track

from labctl.bootstrap import add_music_folder
from scenarios.checks.context import KnownRedError, check
from scenarios.checks.tag_files import cover_jpeg, write
from scenarios.checks.tag_set import CASES, CHANGES, Expect

if TYPE_CHECKING:
    from music_assistant_client import MusicAssistantClient

    from scenarios.checks.context import CheckContext

# the run's tag folder, at TAGS_PATH in the server
TAGS_DIR = Path("/run/tags")
TAGS_PATH = "/tags"
SYNC_TASK_DOMAIN = "music_sync"
SYNC_BUSY = ("pending", "running")
SYNC_TIMEOUT_S = 60.0
REMOVE_TIMEOUT_S = 30.0
POLL_S = 0.5
# more than the set has tracks, so one listing holds them all
LISTING_LIMIT = 500


@check
async def files_read_as_tagged(ctx: CheckContext) -> None:
    """Check each case of the tag test set, then each change to it, as a step of its own.

    The set gets a Local files source of its own, removed again at the end. A failed case does
    not stop the others: the check fails after the last one and names every failed case.
    """
    count = await _track_count(ctx.client)
    instance_id = ""
    failed: list[str] = []
    try:
        with ctx.step("source_synced"):
            await asyncio.to_thread(_write_set)
            instance_id = await add_music_folder(ctx.client, TAGS_PATH)
            await _sync(ctx.client, instance_id)
        tracks = await _library_tracks(ctx.client, instance_id)
        albums: dict[str, Album] = {}
        for case in CASES:
            with _going_on(failed, case.name, case.issues), ctx.step(case.name, case.issues):
                found = await _mismatches(ctx.client, albums, tracks, case.expect, case.own_albums)
                found += [f"{path}: in the library" for path in case.absent if _has(tracks, path)]
                assert not found, "; ".join(found)

        with ctx.step("changes_synced"):
            await asyncio.to_thread(_change_set)
            await _sync(ctx.client, instance_id)
        changed = await _library_tracks(ctx.client, instance_id)
        albums.clear()
        for change in CHANGES:
            with (
                _going_on(failed, change.name, change.issues),
                ctx.step(change.name, change.issues),
            ):
                found = [
                    f"{file.path}: not in the library before the change"
                    for file in change.files
                    if not _has(tracks, file.path)
                ]
                found += await _mismatches(ctx.client, albums, changed, change.expect)
                found += [
                    f"{path}: in the library" for path in change.absent if _has(changed, path)
                ]
                assert not found, "; ".join(found)
        assert not failed, f"{len(failed)} cases failed:\n" + "\n".join(failed)
    finally:
        with ctx.step("source_removed"):
            if instance_id:
                await ctx.client.send_command("config/providers/remove", instance_id=instance_id)
            await _until_count(ctx.client, count)
            await asyncio.to_thread(_clear_folder)


@contextlib.contextmanager
def _going_on(failed: list[str], name: str, issues: tuple[str, ...]) -> Iterator[None]:
    """Note a failed case in `failed` instead of raising; a known red one ends just itself."""
    try:
        yield
    except AssertionError as err:
        refs = f" ({' '.join(issues)})" if issues else ""
        # the first line is the case's own message, pytest's explanation follows it
        message = str(err).partition("\n")[0]
        failed.append(f"{name}{refs}: {message}")
    except KnownRedError:
        pass


def _write_set() -> None:
    """Write every file of the set and of its changes into the tag folder."""
    cover = cover_jpeg()
    for case in CASES:
        for file in case.files:
            write(TAGS_DIR, file, cover)
    for change in CHANGES:
        for file in change.files:
            write(TAGS_DIR, file, cover)


def _change_set() -> None:
    """Write the changed files of the set again and delete the deleted ones."""
    cover = cover_jpeg()
    for change in CHANGES:
        for file in change.write:
            write(TAGS_DIR, file, cover)
        for path in change.delete:
            (TAGS_DIR / path).unlink()


def _clear_folder() -> None:
    """Empty the tag folder; the folder itself is the server's mount."""
    for path in TAGS_DIR.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


async def _sync(client: MusicAssistantClient, instance_id: str) -> None:
    """Sync the source and wait until every sync of it is done, one finished after the request."""
    since = datetime.now(UTC)
    await client.send_command("music/sync", providers=[instance_id])
    deadline = time.monotonic() + SYNC_TIMEOUT_S
    while not await _synced_since(client, instance_id, since):
        assert time.monotonic() < deadline, f"source not synced after {SYNC_TIMEOUT_S:.0f} s"
        await asyncio.sleep(POLL_S)


async def _synced_since(client: MusicAssistantClient, instance_id: str, since: datetime) -> bool:
    """Whether no sync task of the source is busy and one finished after `since`."""
    listed: list[dict[str, Any]] = await client.send_command("tasks/list")
    syncs = [
        task
        for task in listed
        if (task.get("metadata") or {}).get("task_domain") == SYNC_TASK_DOMAIN
        and task["metadata"].get("provider_instance") == instance_id
    ]
    finished = [
        datetime.fromisoformat(task["finished_at"]) for task in syncs if task["finished_at"]
    ]
    idle = all(task["status"] not in SYNC_BUSY for task in syncs)
    return idle and any(at >= since for at in finished)


async def _track_count(client: MusicAssistantClient) -> int:
    """Return the number of tracks in the library."""
    count: int = await client.send_command("music/tracks/count")
    return count


async def _until_count(client: MusicAssistantClient, expected: int) -> None:
    """Wait until the library holds `expected` tracks again."""
    deadline = time.monotonic() + REMOVE_TIMEOUT_S
    while (count := await _track_count(client)) != expected:
        assert time.monotonic() < deadline, (
            f"library has {count} tracks {REMOVE_TIMEOUT_S:.0f} s after the source went, "
            f"expected {expected}"
        )
        await asyncio.sleep(POLL_S)


async def _library_tracks(client: MusicAssistantClient, instance_id: str) -> dict[str, Track]:
    """Return the library tracks of the source by the NFC form of their path in it."""
    listed: list[dict[str, Any]] = await client.send_command(
        "music/tracks/library_items", provider=instance_id, limit=LISTING_LIMIT, summary=False
    )
    tracks: dict[str, Track] = {}
    for item in listed:
        track = Track.from_dict(item)
        for mapping in track.provider_mappings:
            if mapping.provider_instance == instance_id:
                tracks[_nfc(mapping.item_id)] = track
    return tracks


async def _mismatches(
    client: MusicAssistantClient,
    albums: dict[str, Album],
    tracks: dict[str, Track],
    expected: tuple[Expect, ...],
    own_albums: bool = False,
) -> list[str]:
    """Return how the library differs from the expected tracks, one line per difference.

    `albums` caches the library albums by id between calls.
    """
    found: list[str] = []
    path_of_track: dict[str, str] = {}
    path_of_album: dict[str, str] = {}
    for expect in expected:
        track = tracks.get(_nfc(expect.path))
        if track is None:
            found.append(f"{expect.path}: not in the library")
            continue
        if (other := path_of_track.setdefault(track.item_id, expect.path)) != expect.path:
            found.append(f"{expect.path}: one library track with {other}")
        on = await _track_albums(client, albums, track)
        found += [f"{expect.path}: {line}" for line in _differences(expect, track, on)]
        for album in on if own_albums else ():
            if (other := path_of_album.setdefault(album.item_id, expect.path)) != expect.path:
                found.append(f"{expect.path}: on the album of {other}")
    return found


async def _track_albums(
    client: MusicAssistantClient, albums: dict[str, Album], track: Track
) -> list[Album]:
    """Return the library albums the library track is on."""
    found = await client.music.get_track_albums(track.item_id, "library")
    for album in found:
        if album.item_id not in albums:
            albums[album.item_id] = await client.music.get_album(album.item_id, "library")
    return [albums[album.item_id] for album in found]


def _differences(expect: Expect, track: Track, albums: list[Album]) -> list[str]:
    """Return the expected fields the track or its one album has otherwise."""
    album = albums[0] if len(albums) == 1 else None
    actual: dict[str, object] = {
        "title": track.name,
        "artists": tuple(artist.name for artist in track.artists),
        "albums": tuple(sorted(album.name for album in albums)),
        "album_artists": tuple(artist.name for artist in album.artists) if album else None,
        "album_type": album.album_type.value if album else None,
        "track_number": track.track_number,
        "disc_number": track.disc_number,
        "isrcs": frozenset(value for kind, value in track.external_ids if kind == ExternalID.ISRC),
        "mbid": track.mbid or "",
        "barcode": next(
            (value for kind, value in album.external_ids if kind == ExternalID.BARCODE), None
        )
        if album
        else None,
        "genres": frozenset(track.metadata.genres or ()),
        "lyrics": bool(track.metadata.lyrics),
        "lrc_lyrics": track.metadata.lrc_lyrics,
        "image": any(image.type == ImageType.THUMB for image in track.metadata.images or ()),
    }
    lines = []
    for field in dataclasses.fields(Expect):
        wanted = getattr(expect, field.name)
        if field.name == "path" or wanted is None:
            continue
        if field.name == "albums":
            wanted = tuple(sorted(wanted))
        if _comparable(wanted) != _comparable(actual[field.name]):
            lines.append(f"{field.name} {actual[field.name]!r}, expected {wanted!r}")
    return lines


def _has(tracks: dict[str, Track], path: str) -> bool:
    """Whether the file or CUE track at `path` is a library track."""
    return _nfc(path) in tracks


def _nfc(path: str) -> str:
    """Return a path or name in Unicode NFC."""
    return unicodedata.normalize("NFC", path)


def _comparable(value: object) -> object:
    """Return a value with its strings, also those in a tuple or frozenset, in Unicode NFC."""
    if isinstance(value, str):
        return _nfc(value)
    if isinstance(value, tuple):
        return tuple(_comparable(item) for item in value)
    if isinstance(value, frozenset):
        return frozenset(_comparable(item) for item in value)
    return value
