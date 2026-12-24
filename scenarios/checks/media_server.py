"""Media server checks: what Music Assistant makes of a server that scanned the media library."""

from __future__ import annotations

import asyncio
import json
import time
from itertools import accumulate
from pathlib import Path
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import ExternalID, ProviderFeature
from music_assistant_models.media_items import Album, Track

from labctl.media_library import MediaLibrary
from labctl.media_server import MEDIA_SERVERS
from scenarios.checks.context import check
from scenarios.checks.queue import HEARD_MIN_S, HEARD_TIMEOUT_S, hear, play_media, stop

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from music_assistant_models.media_items import Artist, Audiobook, ItemMapping

    from labctl.media_library import MediaAlbum, MediaTrack
    from scenarios.checks.context import CheckContext

IDS_ISSUES = ("#7648", "server#9321")

LIBRARY_FILE = Path("/src/tones/media.json")
# what the server itself reported once it had scanned the library, one file per listing
LISTINGS_DIR = Path("/run/media")
LIBRARY_LIMIT = 500
# bootstrap only waits for the number of tracks
SYNC_TIMEOUT_S = 30.0
CHAPTERS_TIMEOUT_S = 30.0
POLL_S = 0.5
SHOWN_ITEMS = 3
FOLDERS = ("artists", "albums", "tracks")
ID_NAMES = {
    ExternalID.MB_ALBUM: "release id",
    ExternalID.MB_RELEASEGROUP: "release group id",
    ExternalID.MB_RECORDING: "recording id",
    ExternalID.MB_TRACK: "release track id",
}


@check
async def library_syncs(ctx: CheckContext, server: str) -> None:
    """Check the library holds the media library's artists, albums and tracks with their details."""
    library = MediaLibrary.load(LIBRARY_FILE)
    media_server = MEDIA_SERVERS[server]

    with ctx.step("artists"):
        expected = media_server.artists(library)
        deadline = time.monotonic() + SYNC_TIMEOUT_S
        while (found := await _artist_names(ctx)) != expected:
            assert time.monotonic() < deadline, f"artists {_difference(found, expected)}"
            await asyncio.sleep(POLL_S)

    with ctx.step("albums"):
        albums = await ctx.client.music.get_library_albums(limit=LIBRARY_LIMIT)
        found_albums = {(album.name, _names(album.artists), album.year) for album in albums}
        expected_albums = {
            (a.title, media_server.album_artist(a), int(a.date[:4])) for a in library.albums
        }
        assert found_albums == expected_albums, (
            f"albums {_difference(found_albums, expected_albums)}"
        )

    tracks = await ctx.client.music.get_library_tracks(limit=LIBRARY_LIMIT)
    positions = _positions(library)
    with ctx.step("discs"):
        found_positions = [_position(track) for track in tracks]
        assert sorted(found_positions) == sorted(positions), (
            f"(album, disc, track) {_difference(set(found_positions), set(positions))}"
        )

    with ctx.step("tracks"):
        wrong = []
        for track in tracks:
            wanted = positions[_position(track)]
            title, artists = _title(track, wanted), _names(track.artists)
            if (title, artists) != (wanted.title, wanted.artist):
                wrong.append(f"{title!r} by {artists}, not {wanted.title!r} by {wanted.artist}")
        assert not wrong, _summary(wrong, len(tracks))


@check
async def ids_match(ctx: CheckContext, server: str) -> None:
    """Check every MusicBrainz id the server reports arrives, stored as the type it is."""
    library = MediaLibrary.load(LIBRARY_FILE)
    positions = _positions(library)
    albums = [item for item in await _browse(ctx, server, "albums") if isinstance(item, Album)]
    tracks = [item for item in await _browse(ctx, server, "tracks") if isinstance(item, Track)]
    expected_albums = {album.title: _album_ids(album) for album in library.albums}

    with ctx.step("listed"):
        titles, places = {album.name for album in albums}, {_position(track) for track in tracks}
        assert titles == set(expected_albums), f"albums {_difference(titles, set(expected_albums))}"
        assert places == set(positions), (
            f"(album, disc, track) {_difference(places, set(positions))}"
        )

    with ctx.step("server_reports_ids", IDS_ISSUES):
        # tells a server that stopped reporting ids from Music Assistant misreading them
        silent = [
            item.name
            for listing, items in (("albums", albums), ("tracks", tracks))
            for item in items
            if (ids := _expected(item, expected_albums, positions))
            and not any(value in _reported(item, server, listing) for value in ids.values())
        ]
        assert not silent, (
            f"{server} reports no MusicBrainz id for {_summary(silent, len(albums) + len(tracks))}"
        )

    with ctx.step("albums", IDS_ISSUES):
        _assert_ids(albums, expected_albums, positions, server, "albums")

    with ctx.step("tracks", IDS_ISSUES):
        _assert_ids(tracks, expected_albums, positions, server, "tracks")


@check
async def browses(ctx: CheckContext, server: str) -> None:
    """Check the server's folders open, and an artist leads to its album and the album's tracks."""
    library = MediaLibrary.load(LIBRARY_FILE)
    instance_id = _instance_id(ctx, server)

    with ctx.step("folders"):
        paths = {getattr(item, "path", None) for item in await _browse(ctx, server, "")}
        missing = {f"{instance_id}://{folder}" for folder in FOLDERS} - paths
        assert not missing, f"no folder {', '.join(sorted(missing))}"

    # an album by the artist of its tracks, so the artist's own page lists it
    album = next(a for a in library.albums if all(t.artist == a.artist for t in a.tracks))
    with ctx.step("artist_albums"):
        [artist] = [
            item for item in await _browse(ctx, server, "artists") if item.name == album.artist
        ]
        found = await ctx.client.music.get_artist_albums(_item_id(artist, server), instance_id)
        assert [a.name for a in found] == [album.title], (
            f"{album.artist} has the albums {[a.name for a in found]}, not {album.title!r}"
        )

    with ctx.step("album_tracks"):
        tracks = await ctx.client.music.get_album_tracks(_item_id(found[0], server), instance_id)
        names = [track.name for track in sorted(tracks, key=_position)]
        assert names == [track.title for track in album.tracks], f"{album.title} has {names}"


@check
async def track_plays(ctx: CheckContext, role: str) -> None:
    """Check a track of the server is heard on the player."""
    queue_id = ctx.player_id(role)
    wanted = max(MediaLibrary.load(LIBRARY_FILE).tracks, key=lambda track: track.duration_s)
    [track] = await ctx.client.music.get_library_tracks(search=wanted.title, limit=1)
    try:
        started = await play_media(ctx, queue_id, [track], ())
        with ctx.step("heard"):
            heard = await hear(ctx, role, wanted.tone, started, HEARD_MIN_S, HEARD_TIMEOUT_S)
        ctx.record_property("heard_s", round(heard.t0 - started, 2))
    finally:
        await stop(ctx, queue_id)


@check
async def audiobook_syncs(ctx: CheckContext, server: str) -> None:
    """Check the library holds the media library's audiobook, once, with its author and chapters."""
    expected = MediaLibrary.load(LIBRARY_FILE).audiobook

    with ctx.step("audiobook"):
        deadline = time.monotonic() + SYNC_TIMEOUT_S
        while not (books := await ctx.client.music.get_library_audiobooks(limit=LIBRARY_LIMIT)):
            assert time.monotonic() < deadline, "no audiobook in the library"
            await asyncio.sleep(POLL_S)
        found = [(book.name, book.artist_str) for book in books]
        assert found == [(expected.title, expected.artist)], f"the audiobooks are {found}"

    with ctx.step("chapters"):
        ends = list(accumulate(chapter.duration_s for chapter in expected.tracks))
        titles = [chapter.title for chapter in expected.tracks]
        wanted = list(zip(titles, [0.0, *ends[:-1]], ends, strict=True))
        instance_id = _instance_id(ctx, server, ProviderFeature.LIBRARY_AUDIOBOOKS)
        item_id = _item_id(books[0], server)
        # the first look at a book makes the server get its chapters, in the background
        deadline = time.monotonic() + CHAPTERS_TIMEOUT_S
        while (chapters := await _chapters(ctx, item_id, instance_id)) != wanted:
            assert time.monotonic() < deadline, f"(chapter, start, end) is {chapters}, not {wanted}"
            await asyncio.sleep(POLL_S)


async def _chapters(
    ctx: CheckContext, item_id: str, instance_id: str
) -> list[tuple[str, float, float]]:
    """Title, start and end of an audiobook's chapters, in whole seconds."""
    book = await ctx.client.music.get_audiobook(item_id, instance_id)
    return [(c.name, round(c.start), round(c.end or 0)) for c in book.metadata.chapters or ()]


async def _artist_names(ctx: CheckContext) -> set[str]:
    """Names of the library's artists."""
    return {a.name for a in await ctx.client.music.get_library_artists(limit=LIBRARY_LIMIT)}


async def _browse(ctx: CheckContext, server: str, folder: str) -> list[Any]:
    """Items of a folder of the server's provider, which carry all their details."""
    return await ctx.client.music.browse(f"{_instance_id(ctx, server)}://{folder}")


def _instance_id(
    ctx: CheckContext, server: str, feature: ProviderFeature = ProviderFeature.LIBRARY_TRACKS
) -> str:
    """Instance id of the server's provider with `feature`; each library has its own."""
    [instance_id] = [
        p.instance_id
        for p in ctx.client.providers
        if p.domain == server and feature in p.supported_features
    ]
    return instance_id


def _item_id(item: Album | Artist | Audiobook | Track, server: str) -> str:
    """Id of an item on the server."""
    [item_id] = [m.item_id for m in item.provider_mappings if m.provider_domain == server]
    return item_id


def _positions(library: MediaLibrary) -> dict[tuple[str, int, int], MediaTrack]:
    """Tracks of the media library by album title, disc and track number."""
    return {(a.title, t.disc, t.number): t for a in library.albums for t in a.tracks}


def _position(track: Track) -> tuple[str, int, int]:
    """Album title, disc and track number of a track."""
    return (track.album.name if track.album else "", track.disc_number, track.track_number)


def _title(track: Track, expected: MediaTrack) -> str:
    """Title of a track as its file has it, when it is that of `expected`, else as it is."""
    # the server takes a version such as "(edit)" and a "(feat. ...)" out of the name
    title = f"{track.name} ({track.version})" if track.version else track.name
    return expected.title if expected.title.split(" (feat.")[0] == title else title


def _names(artists: Iterable[Artist | ItemMapping]) -> str:
    """Names of an item's artists in one string."""
    return " + ".join(artist.name for artist in artists)


def _difference(found: set[Any], expected: set[Any]) -> str:
    """Describe what `found` lacks and has too many."""
    return f"missing: {sorted(expected - found)}, unexpected: {sorted(found - expected)}"


def _summary(wrong: list[str], total: int) -> str:
    """Count the wrong items and name the first few; they tend to be wrong in the same way."""
    return f"{len(wrong)} of {total}, such as {'; '.join(wrong[:SHOWN_ITEMS])}"


def _album_ids(album: MediaAlbum) -> dict[ExternalID, str]:
    """MusicBrainz ids of an album by the type Music Assistant should store them as."""
    ids = {
        ExternalID.MB_ALBUM: album.release_id,
        ExternalID.MB_RELEASEGROUP: album.release_group_id,
    }
    return {kind: value for kind, value in ids.items() if value}


def _track_ids(track: MediaTrack) -> dict[ExternalID, str]:
    """MusicBrainz ids of a track by the type Music Assistant should store them as."""
    ids = {ExternalID.MB_RECORDING: track.recording_id, ExternalID.MB_TRACK: track.track_id}
    return {kind: value for kind, value in ids.items() if value}


def _expected(
    item: Album | Track,
    albums: Mapping[str, dict[ExternalID, str]],
    positions: Mapping[tuple[str, int, int], MediaTrack],
) -> dict[ExternalID, str]:
    """MusicBrainz ids of a library item's file, by type."""
    return albums[item.name] if isinstance(item, Album) else _track_ids(positions[_position(item)])


def _reported(item: Album | Track, server: str, listing: str) -> str:
    """Return the server's own answer about an item, as JSON."""
    raw = json.loads((LISTINGS_DIR / f"{listing}.json").read_text())
    return json.dumps(MEDIA_SERVERS[server].items(raw)[_item_id(item, server)])


def _assert_ids(
    items: Iterable[Album | Track],
    albums: Mapping[str, dict[ExternalID, str]],
    positions: Mapping[tuple[str, int, int], MediaTrack],
    server: str,
    listing: str,
) -> None:
    """Fail when an item has an id of another type or item, or lacks one the server reports."""
    items = list(items)
    wrong = []
    for item in items:
        expected = _expected(item, albums, positions)
        found = {(kind, value) for kind, value in item.external_ids if kind in ID_NAMES}
        problems = [
            f"its {ID_NAMES[kind]} is {_id_name(value, expected)} {value}"
            for kind, value in sorted(found)
            if value != expected.get(kind)
        ]
        # a server may report one type only, such as Plex the release track id
        reported = _reported(item, server, listing)
        problems += [
            f"it lacks its {ID_NAMES[kind]} {value}"
            for kind, value in expected.items()
            if (kind, value) not in found and value in reported
        ]
        if problems:
            wrong.append(f"{item.name}: {', '.join(problems)}")
    assert not wrong, _summary(wrong, len(items))


def _id_name(value: str, expected: Mapping[ExternalID, str]) -> str:
    """Name what an id really is among the ids of the item's file."""
    return next((f"the {ID_NAMES[k]}" for k, v in expected.items() if v == value), "unknown")
