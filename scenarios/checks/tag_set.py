"""The tag test set: files with the tag shapes users have, and what the library must make of them.

Every name is invented, so a lookup at MusicBrainz finds nothing and the outcome never depends on
the internet. Issue refs: "#NNNN" is a music-assistant/support issue, "d#NNNN" a discussion.
"""

from __future__ import annotations

import dataclasses
import unicodedata
from collections.abc import Mapping

type TagValue = str | tuple[str, ...]

# valid MusicBrainz ids that belong to nothing
MBID = "7a65c0de-0000-4000-8000-{:012d}"
# CUE tracks are library tracks of the CUE sheet, numbered within it
CUE_TRACK = "{}::track{:02d}"
# placeholder ISRC of old EAC rips
PLACEHOLDER_ISRC = "000000000000"
UNKNOWN_ARTIST = "[unknown]"
VARIOUS_ARTISTS = "Various Artists"
ID3V23 = 3
ID3V24 = 4


@dataclasses.dataclass(frozen=True)
class Audio:
    """A generated audio file: a short tone in the container of its extension, with these tags.

    Keys are the container's own: Vorbis field names for FLAC, Ogg and Opus; ID3 frame ids, with
    `TXXX:<description>`, `UFID:<owner>` and `USLT`, for MP3 and WAV; atoms for M4A, `trkn` and
    `disk` as "4/19". A tuple is a multi-value tag: repeated Vorbis fields, one NUL-separated ID3
    frame or one MP4 atom with a value each.
    """

    path: str
    tags: Mapping[str, TagValue] = dataclasses.field(default_factory=dict)
    cover: bool = False
    # ID3v2 version of MP3 and WAV tags, and whether an MP3 also ends in an ID3v1 tag
    id3: int = ID3V24
    id3v1: bool = False
    seconds: float = 2.0


@dataclasses.dataclass(frozen=True)
class Text:
    """A generated text file, such as a CUE sheet, in the given encoding."""

    path: str
    text: str
    encoding: str = "utf-8"


@dataclasses.dataclass(frozen=True)
class Expect:
    """What the library holds for the track of one file; a field left None is not checked.

    `path` is the file's path in the tag folder, or `CUE_TRACK` of a CUE sheet's path. Names
    compare in Unicode NFC. `albums` names every library album the track is on, `()` for none;
    `mbid` is `""` for a track without one. `barcode` is the album's, as the GTIN-14 the library
    stores. A track without an album has no track number in the library.
    """

    path: str
    title: str | None = None
    artists: tuple[str, ...] | None = None
    albums: tuple[str, ...] | None = None
    album_artists: tuple[str, ...] | None = None
    album_type: str | None = None
    track_number: int | None = None
    disc_number: int | None = None
    isrcs: frozenset[str] | None = None
    mbid: str | None = None
    barcode: str | None = None
    genres: frozenset[str] | None = None
    lyrics: bool | None = None
    lrc_lyrics: str | None = None
    image: bool | None = None


@dataclasses.dataclass(frozen=True)
class TagCase:
    """One case: its files, what the library makes of them and the issues it guards.

    Each expected file is a library track of its own. `absent` lists tracks the library must not
    hold, and with `own_albums` the expected tracks are each on another library album. A track
    with more than one artist needs names no other case uses: the library lists the artists of a
    track in the order it first saw each of them.
    """

    name: str
    issues: tuple[str, ...]
    files: tuple[Audio | Text, ...]
    expect: tuple[Expect, ...]
    absent: tuple[str, ...] = ()
    own_albums: bool = False


@dataclasses.dataclass(frozen=True)
class Change:
    """Files written with the set, changed after its first sync, and what the next sync makes of it.

    `write` writes files again, with other tags, and `delete` removes files.
    """

    name: str
    issues: tuple[str, ...]
    files: tuple[Audio, ...]
    write: tuple[Audio, ...] = ()
    delete: tuple[str, ...] = ()
    expect: tuple[Expect, ...] = ()
    absent: tuple[str, ...] = ()


NFD_ARTIST = unicodedata.normalize("NFD", "Tagset Åsa Ñuñez")
NFD_ALBUM = unicodedata.normalize("NFD", "Über Smörgåsbord")
NFD_TITLE = unicodedata.normalize("NFD", "Crème Brûlée Déjà Vu")
CYRILLIC_ARTIST = "Ансамбль Тагсет"
CYRILLIC_ALBUM = "Тагсет Альбом"
CYRILLIC_TITLES = ("Первая Тагсет", "Вторая Тагсет")
LRC_RAW = (
    "[ar:Tagset Gorse]\n[ti:Stacked Times]\n[00:00.50]First line\n[00:01.00][00:01.50]Chorus line\n"
)
LRC_NORMALIZED = "[00:00.50]First line\n[00:01.00]Chorus line\n[00:01.50]Chorus line"

CASES: tuple[TagCase, ...] = (
    TagCase(
        "flac_picard",
        (),
        (
            Audio(
                "Tagset Alder/Picard Album/04 - Repeated Fields.flac",
                {
                    "TITLE": "Repeated Fields",
                    "ARTIST": "Tagset Alder & Tagset Birch",
                    "ARTISTS": ("Tagset Alder", "Tagset Birch"),
                    "ALBUM": "Picard Album",
                    "ALBUMARTIST": "Tagset Alder",
                    "ARTISTSORT": "Alder, Tagset & Birch, Tagset",
                    "ALBUMARTISTSORT": "Alder, Tagset",
                    "TRACKNUMBER": "4",
                    "TRACKTOTAL": "19",
                    "DISCNUMBER": "1",
                    "DISCTOTAL": "2",
                    "TOTALDISCS": "2",
                    "DATE": "2021-05-07",
                    "ORIGINALDATE": "2020-01-01",
                    "GENRE": ("Tagset Wave", "Tagset Folk"),
                    "ISRC": ("QZTAG2600001", "QZTAG2600002"),
                    "BARCODE": "2000000000015",
                    "MUSICBRAINZ_TRACKID": MBID.format(1),
                    "MUSICBRAINZ_RELEASETRACKID": MBID.format(2),
                    "MUSICBRAINZ_ALBUMID": MBID.format(3),
                    "MUSICBRAINZ_RELEASEGROUPID": MBID.format(4),
                    "MUSICBRAINZ_ARTISTID": (MBID.format(5), MBID.format(6)),
                    "MUSICBRAINZ_ALBUMARTISTID": MBID.format(5),
                },
                cover=True,
            ),
        ),
        (
            Expect(
                "Tagset Alder/Picard Album/04 - Repeated Fields.flac",
                title="Repeated Fields",
                artists=("Tagset Alder", "Tagset Birch"),
                albums=("Picard Album",),
                album_artists=("Tagset Alder",),
                track_number=4,
                disc_number=1,
                isrcs=frozenset({"QZTAG2600001", "QZTAG2600002"}),
                mbid=MBID.format(1),
                barcode="02000000000015",
                genres=frozenset({"Tagset Wave", "Tagset Folk"}),
                image=True,
            ),
        ),
    ),
    TagCase(
        "mp3_id3v24_with_v1",
        (),
        (
            Audio(
                "Tagset Cedar/Frames Album/04 - Null Separated.mp3",
                {
                    "TIT2": "Null Separated",
                    "TPE1": ("Tagset Cedar", "Tagset Dune"),
                    "TXXX:ARTISTS": ("Tagset Cedar", "Tagset Dune"),
                    "TALB": "Frames Album",
                    "TPE2": "Tagset Cedar",
                    "TRCK": "4/19",
                    "TPOS": "1/2",
                    "TDRC": "2022",
                    "TCON": ("Tagset Wave", "Tagset Folk"),
                    "TSRC": "QZTAG2600003",
                    "TXXX:BARCODE": "2000000000022",
                    "UFID:http://musicbrainz.org": MBID.format(7),
                    "TXXX:MusicBrainz Album Id": MBID.format(8),
                    "TXXX:MusicBrainz Artist Id": (MBID.format(9), MBID.format(10)),
                    "TXXX:MusicBrainz Album Artist Id": MBID.format(9),
                },
                cover=True,
                id3v1=True,
            ),
        ),
        (
            Expect(
                "Tagset Cedar/Frames Album/04 - Null Separated.mp3",
                title="Null Separated",
                artists=("Tagset Cedar", "Tagset Dune"),
                albums=("Frames Album",),
                album_artists=("Tagset Cedar",),
                track_number=4,
                disc_number=1,
                isrcs=frozenset({"QZTAG2600003"}),
                mbid=MBID.format(7),
                barcode="02000000000022",
                genres=frozenset({"Tagset Wave", "Tagset Folk"}),
                image=True,
            ),
        ),
    ),
    TagCase(
        "mp3_id3v24",
        (),
        (
            Audio(
                "Tagset Elm/Plain Album/07 - Plain Frames.mp3",
                {
                    "TIT2": "Plain Frames",
                    "TPE1": "Tagset Elm",
                    "TALB": "Plain Album",
                    "TPE2": "Tagset Elm",
                    "TRCK": "7",
                    "USLT": "A plain line\nAnother plain line",
                },
            ),
        ),
        (
            Expect(
                "Tagset Elm/Plain Album/07 - Plain Frames.mp3",
                title="Plain Frames",
                artists=("Tagset Elm",),
                albums=("Plain Album",),
                track_number=7,
                lyrics=True,
                image=False,
            ),
        ),
    ),
    TagCase(
        "mp3_id3v23_with_v1",
        (),
        (
            Audio(
                "Tagset Fir/Legacy Album/04 - Semicolon List.mp3",
                {
                    "TIT2": "Semicolon List",
                    "TPE1": "Tagset Fir; Tagset Rowan",
                    "TALB": "Legacy Album",
                    "TPE2": "Tagset Fir",
                    "TRCK": "4/19",
                    "TPOS": "1/2",
                    "TCON": "Tagset Wave; Tagset Folk",
                    "TSRC": "QZTAG2600004",
                },
                cover=True,
                id3=ID3V23,
                id3v1=True,
            ),
        ),
        (
            Expect(
                "Tagset Fir/Legacy Album/04 - Semicolon List.mp3",
                title="Semicolon List",
                artists=("Tagset Fir", "Tagset Rowan"),
                albums=("Legacy Album",),
                album_artists=("Tagset Fir",),
                track_number=4,
                disc_number=1,
                isrcs=frozenset({"QZTAG2600004"}),
                genres=frozenset({"Tagset Wave", "Tagset Folk"}),
                image=True,
            ),
        ),
    ),
    TagCase(
        "mp3_id3v23",
        (),
        (
            Audio(
                "Tagset Gale/Bare Album/02 - Bare Frames.mp3",
                {
                    "TIT2": "Bare Frames",
                    "TPE1": "Tagset Gale",
                    "TALB": "Bare Album",
                    "TPE2": "Tagset Gale",
                    "TRCK": "2",
                    "USLT": "A legacy line",
                },
                id3=ID3V23,
            ),
        ),
        (
            Expect(
                "Tagset Gale/Bare Album/02 - Bare Frames.mp3",
                title="Bare Frames",
                artists=("Tagset Gale",),
                albums=("Bare Album",),
                track_number=2,
                lyrics=True,
            ),
        ),
    ),
    TagCase(
        "m4a_atoms",
        (),
        (
            Audio(
                "Tagset Haze/Atoms Album/04 - Atom List.m4a",
                {
                    "©nam": "Atom List",
                    "©ART": "Tagset Haze & Tagset Iris",
                    "aART": "Tagset Haze",
                    "©alb": "Atoms Album",
                    "trkn": "4/19",
                    "disk": "1/2",
                    "©gen": "Tagset Wave",
                    "©day": "2023",
                    "©lyr": "Ünïcödé lyric line",
                    "----:com.apple.iTunes:ARTISTS": ("Tagset Haze", "Tagset Iris"),
                    "----:com.apple.iTunes:ISRC": "QZTAG2600005",
                    "----:com.apple.iTunes:BARCODE": "2000000000039",
                    "----:com.apple.iTunes:MusicBrainz Track Id": MBID.format(11),
                },
                cover=True,
            ),
        ),
        (
            Expect(
                "Tagset Haze/Atoms Album/04 - Atom List.m4a",
                title="Atom List",
                artists=("Tagset Haze", "Tagset Iris"),
                albums=("Atoms Album",),
                album_artists=("Tagset Haze",),
                track_number=4,
                disc_number=1,
                isrcs=frozenset({"QZTAG2600005"}),
                mbid=MBID.format(11),
                barcode="02000000000039",
                genres=frozenset({"Tagset Wave"}),
                lyrics=True,
                image=True,
            ),
        ),
    ),
    TagCase(
        "wav_id3",
        (),
        (
            Audio(
                "Tagset Jade/Wave Album/01 - Wave Chunk.wav",
                {
                    "TIT2": "Wave Chunk",
                    "TPE1": "Tagset Jade",
                    "TALB": "Wave Album",
                    "TPE2": "Tagset Jade",
                    "TRCK": "1",
                },
                id3=ID3V23,
            ),
        ),
        (
            Expect(
                "Tagset Jade/Wave Album/01 - Wave Chunk.wav",
                title="Wave Chunk",
                artists=("Tagset Jade",),
                albums=("Wave Album",),
                track_number=1,
            ),
        ),
    ),
    TagCase(
        "ogg_vorbis",
        (),
        (
            Audio(
                "Tagset Kelp/Vorbis Album/04 - Vorbis Fields.ogg",
                {
                    "TITLE": "Vorbis Fields",
                    "ARTIST": ("Tagset Kelp", "Tagset Lark"),
                    "ALBUM": "Vorbis Album",
                    "ALBUMARTIST": "Tagset Kelp",
                    "TRACKNUMBER": "4/19",
                    "DISCNUMBER": "1/2",
                    "GENRE": ("Tagset Wave", "Tagset Folk"),
                },
            ),
        ),
        (
            Expect(
                "Tagset Kelp/Vorbis Album/04 - Vorbis Fields.ogg",
                title="Vorbis Fields",
                artists=("Tagset Kelp", "Tagset Lark"),
                albums=("Vorbis Album",),
                album_artists=("Tagset Kelp",),
                track_number=4,
                disc_number=1,
                genres=frozenset({"Tagset Wave", "Tagset Folk"}),
            ),
        ),
    ),
    TagCase(
        "opus",
        (),
        (
            Audio(
                "Tagset Moss/Opus Album/02 - Opus Picture.opus",
                {
                    "TITLE": "Opus Picture",
                    "ARTIST": "Tagset Moss",
                    "ALBUM": "Opus Album",
                    "ALBUMARTIST": "Tagset Moss",
                    "TRACKNUMBER": "2",
                    "GENRE": "Tagset Wave; Tagset Folk",
                    "LYRICS": "An opus line\nAnother opus line",
                },
                cover=True,
            ),
        ),
        (
            Expect(
                "Tagset Moss/Opus Album/02 - Opus Picture.opus",
                title="Opus Picture",
                artists=("Tagset Moss",),
                albums=("Opus Album",),
                track_number=2,
                genres=frozenset({"Tagset Wave", "Tagset Folk"}),
                lyrics=True,
                image=True,
            ),
        ),
    ),
    TagCase(
        "unicode_nfc",
        (),
        (
            Audio(
                "Tagset Noël/Café Album/01 - Façade Naïve.flac",
                {
                    "TITLE": "Façade Naïve",
                    "ARTIST": "Tagset Noël",
                    "ALBUM": "Café Album",
                    "ALBUMARTIST": "Tagset Noël",
                    "TRACKNUMBER": "1",
                },
            ),
        ),
        (
            Expect(
                "Tagset Noël/Café Album/01 - Façade Naïve.flac",
                title="Façade Naïve",
                artists=("Tagset Noël",),
                albums=("Café Album",),
                album_artists=("Tagset Noël",),
            ),
        ),
    ),
    TagCase(
        "unicode_nfd",
        (),
        (
            Audio(
                f"{NFD_ARTIST}/{NFD_ALBUM}/01 - {NFD_TITLE}.mp3",
                {
                    "TIT2": NFD_TITLE,
                    "TPE1": NFD_ARTIST,
                    "TALB": NFD_ALBUM,
                    "TPE2": NFD_ARTIST,
                    "TRCK": "1/9",
                },
                id3v1=True,
            ),
        ),
        (
            Expect(
                f"{NFD_ARTIST}/{NFD_ALBUM}/01 - {NFD_TITLE}.mp3",
                title=NFD_TITLE,
                artists=(NFD_ARTIST,),
                albums=(NFD_ALBUM,),
                album_artists=(NFD_ARTIST,),
                track_number=1,
            ),
        ),
    ),
    # #6815 is the album folder in the root of the source
    TagCase(
        "no_album_artist",
        ("#7063", "#6815"),
        (
            *(
                Audio(
                    f"Tagset Oak/Lonely Album/0{number} - {title}.flac",
                    {
                        "TITLE": title,
                        "ARTIST": "Tagset Oak",
                        "ALBUM": "Lonely Album",
                        "TRACKNUMBER": str(number),
                    },
                )
                for number, title in enumerate(("Oak One", "Oak Two", "Oak Three"), start=1)
            ),
            Audio(
                "Tagset Pine - Root Album/01 - Pine One.flac",
                {
                    "TITLE": "Pine One",
                    "ARTIST": "Tagset Pine",
                    "ALBUM": "Root Album",
                    "TRACKNUMBER": "1",
                },
            ),
        ),
        (
            *(
                Expect(
                    f"Tagset Oak/Lonely Album/0{number} - {title}.flac",
                    title=title,
                    artists=("Tagset Oak",),
                    albums=("Lonely Album",),
                    album_artists=("Tagset Oak",),
                    track_number=number,
                )
                for number, title in enumerate(("Oak One", "Oak Two", "Oak Three"), start=1)
            ),
            Expect(
                "Tagset Pine - Root Album/01 - Pine One.flac",
                title="Pine One",
                artists=("Tagset Pine",),
                albums=("Root Album",),
                album_artists=("Tagset Pine",),
            ),
        ),
    ),
    TagCase(
        "various_artists_compilation",
        (),
        tuple(
            Audio(
                f"{VARIOUS_ARTISTS}/Tagset Mix Album/0{number} - Mix {artist}.flac",
                {
                    "TITLE": f"Mix {artist}",
                    "ARTIST": f"Tagset {artist}",
                    "ALBUM": "Tagset Mix Album",
                    "ALBUMARTIST": VARIOUS_ARTISTS,
                    "COMPILATION": "1",
                    "TRACKNUMBER": str(number),
                },
            )
            for number, artist in enumerate(("Quill", "Reed", "Sage"), start=1)
        ),
        tuple(
            Expect(
                f"{VARIOUS_ARTISTS}/Tagset Mix Album/0{number} - Mix {artist}.flac",
                title=f"Mix {artist}",
                artists=(f"Tagset {artist}",),
                albums=("Tagset Mix Album",),
                album_artists=(VARIOUS_ARTISTS,),
                album_type="compilation",
                track_number=number,
            )
            for number, artist in enumerate(("Quill", "Reed", "Sage"), start=1)
        ),
    ),
    # an album named after its artist, in a year folder below the artist folder
    TagCase(
        "self_titled_albums",
        ("#7267",),
        tuple(
            Audio(
                f"{artist}/{year} - {artist}/01 - {title}.flac",
                {
                    "TITLE": title,
                    "ARTIST": artist,
                    "ALBUM": artist,
                    "ALBUMARTIST": artist,
                    "DATE": year,
                    "TRACKNUMBER": "1",
                },
            )
            for artist, year, title in (
                ("Tagset Fern", "1994", "Fern Blue"),
                ("Tagset Fern", "2001", "Fern Green"),
                ("Tagset Ferns", "1998", "Ferns Red"),
            )
        ),
        tuple(
            Expect(
                f"{artist}/{year} - {artist}/01 - {title}.flac",
                title=title,
                artists=(artist,),
                albums=(artist,),
                album_artists=(artist,),
            )
            for artist, year, title in (
                ("Tagset Fern", "1994", "Fern Blue"),
                ("Tagset Fern", "2001", "Fern Green"),
                ("Tagset Ferns", "1998", "Ferns Red"),
            )
        ),
        own_albums=True,
    ),
    # #6264 cut a name at its first dot; d#6768 took the track number for the artist
    TagCase(
        "untagged_files",
        ("#6264", "d#6768"),
        (
            Audio("Tagset Untagged/2019 - Folder Album/01 - First Song.mp3"),
            Audio("Tagset Untagged/2019 - Folder Album/02 - Second Song.mp3"),
            Audio("Tagset A. Dotted - Song With Dots.opus"),
        ),
        (
            Expect(
                "Tagset Untagged/2019 - Folder Album/01 - First Song.mp3",
                title="First Song",
                artists=(UNKNOWN_ARTIST,),
            ),
            Expect(
                "Tagset Untagged/2019 - Folder Album/02 - Second Song.mp3",
                title="Second Song",
                artists=(UNKNOWN_ARTIST,),
            ),
            Expect(
                "Tagset A. Dotted - Song With Dots.opus",
                title="Song With Dots",
                artists=("Tagset A. Dotted",),
            ),
        ),
    ),
    TagCase(
        "isrc_placeholder_in_cue",
        ("#6629",),
        tuple(
            file
            for artist, album, titles in (
                ("Tagset Tide", "Cue Album One", ("Tide One", "Tide Two")),
                ("Tagset Vale", "Cue Album Two", ("Vale One", "Vale Two")),
            )
            for file in (
                Audio(f"{artist}/{album}/{album}.flac", seconds=4.0),
                Text(
                    f"{artist}/{album}/{album}.cue",
                    f'PERFORMER "{artist}"\nTITLE "{album}"\nFILE "{album}.flac" WAVE\n'
                    + "".join(
                        f'  TRACK 0{number} AUDIO\n    TITLE "{title}"\n'
                        f'    PERFORMER "{artist}"\n    ISRC {PLACEHOLDER_ISRC}\n'
                        f"    INDEX 01 00:0{2 * (number - 1)}:00\n"
                        for number, title in enumerate(titles, start=1)
                    ),
                ),
            )
        ),
        tuple(
            Expect(
                CUE_TRACK.format(f"{artist}/{album}/{album}.cue", number),
                title=title,
                artists=(artist,),
                albums=(album,),
                isrcs=frozenset(),
            )
            for artist, album, titles in (
                ("Tagset Tide", "Cue Album One", ("Tide One", "Tide Two")),
                ("Tagset Vale", "Cue Album Two", ("Vale One", "Vale Two")),
            )
            for number, title in enumerate(titles, start=1)
        ),
        absent=(
            "Tagset Tide/Cue Album One/Cue Album One.flac",
            "Tagset Vale/Cue Album Two/Cue Album Two.flac",
        ),
    ),
    TagCase(
        "isrc_shared_by_two_titles",
        ("#7255",),
        tuple(
            Audio(
                f"Tagset {artist}/{album}/01 - {title}.flac",
                {
                    "TITLE": title,
                    "ARTIST": f"Tagset {artist}",
                    "ALBUM": album,
                    "ALBUMARTIST": f"Tagset {artist}",
                    "TRACKNUMBER": "1",
                    "ISRC": "QZTAG2600006",
                },
            )
            for artist, album, title in (
                ("Wren", "Shared Album", "Wren Song"),
                ("Yarrow", "Other Album", "Yarrow Tune"),
            )
        ),
        tuple(
            Expect(
                f"Tagset {artist}/{album}/01 - {title}.flac",
                title=title,
                artists=(f"Tagset {artist}",),
                albums=(album,),
            )
            for artist, album, title in (
                ("Wren", "Shared Album", "Wren Song"),
                ("Yarrow", "Other Album", "Yarrow Tune"),
            )
        ),
    ),
    TagCase(
        "broken_musicbrainz_ufid",
        ("#5906",),
        tuple(
            Audio(
                f"Tagset Zinnia/Ufid Album/0{number} - {title}.mp3",
                {
                    "TIT2": title,
                    "TPE1": "Tagset Zinnia",
                    "TALB": "Ufid Album",
                    "TPE2": "Tagset Zinnia",
                    "TRCK": str(number),
                    "UFID:http://musicbrainz.org": ufid,
                },
                id3=ID3V23,
            )
            for number, title, ufid in (
                (1, "Nul Ufid", f"{MBID.format(12)}\x00"),
                (2, "Bad Ufid", "not-a-musicbrainz-id"),
            )
        ),
        (
            Expect(
                "Tagset Zinnia/Ufid Album/01 - Nul Ufid.mp3",
                title="Nul Ufid",
                albums=("Ufid Album",),
                mbid=MBID.format(12),
            ),
            Expect(
                "Tagset Zinnia/Ufid Album/02 - Bad Ufid.mp3",
                title="Bad Ufid",
                albums=("Ufid Album",),
                mbid="",
            ),
        ),
    ),
    TagCase(
        "cue_file_per_track",
        ("#7198",),
        (
            *(
                Audio(
                    f"Tagset Aster/Split Album/0{number} - {title}.flac",
                    {
                        "TITLE": title,
                        "ARTIST": "Tagset Aster",
                        "ALBUM": "Split Album",
                        "ALBUMARTIST": "Tagset Aster",
                        "TRACKNUMBER": str(number),
                    },
                )
                for number, title in enumerate(("Aster One", "Aster Two", "Aster Three"), start=1)
            ),
            Text(
                "Tagset Aster/Split Album/Split Album.cue",
                'PERFORMER "Tagset Aster"\nTITLE "Split Album"\n'
                + "".join(
                    f'FILE "0{number} - {title}.flac" WAVE\n  TRACK 0{number} AUDIO\n'
                    f'    TITLE "{title}"\n    INDEX 01 00:00:00\n'
                    for number, title in enumerate(
                        ("Aster One", "Aster Two", "Aster Three"), start=1
                    )
                ),
            ),
        ),
        tuple(
            Expect(
                f"Tagset Aster/Split Album/0{number} - {title}.flac",
                title=title,
                albums=("Split Album",),
                track_number=number,
            )
            for number, title in enumerate(("Aster One", "Aster Two", "Aster Three"), start=1)
        ),
        absent=tuple(
            CUE_TRACK.format("Tagset Aster/Split Album/Split Album.cue", number)
            for number in (1, 2, 3)
        ),
    ),
    TagCase(
        "cue_without_its_audio",
        ("#6539",),
        (
            *(
                Audio(
                    f"Tagset Briar/Ghost Album/0{number} - {title}.flac",
                    {
                        "TITLE": title,
                        "ARTIST": "Tagset Briar",
                        "ALBUM": "Ghost Album",
                        "ALBUMARTIST": "Tagset Briar",
                        "TRACKNUMBER": str(number),
                    },
                )
                for number, title in enumerate(("Briar One", "Briar Two"), start=1)
            ),
            Text(
                "Tagset Briar/Ghost Album/Ghost Album.cue",
                'PERFORMER "Tagset Briar"\nTITLE "Ghost Album"\nFILE "Ghost Album.flac" WAVE\n'
                '  TRACK 01 AUDIO\n    TITLE "Ghost One"\n    INDEX 01 00:00:00\n'
                '  TRACK 02 AUDIO\n    TITLE "Ghost Two"\n    INDEX 01 00:02:00\n',
            ),
        ),
        tuple(
            Expect(
                f"Tagset Briar/Ghost Album/0{number} - {title}.flac",
                title=title,
                albums=("Ghost Album",),
                track_number=number,
            )
            for number, title in enumerate(("Briar One", "Briar Two"), start=1)
        ),
        absent=tuple(
            CUE_TRACK.format("Tagset Briar/Ghost Album/Ghost Album.cue", number)
            for number in (1, 2)
        ),
    ),
    TagCase(
        "cue_in_cp1251",
        ("#6093",),
        (
            Audio("Tagset Clover/Cyrillic Album/Cyrillic Album.flac", seconds=4.0),
            Text(
                "Tagset Clover/Cyrillic Album/Cyrillic Album.cue",
                f'PERFORMER "{CYRILLIC_ARTIST}"\nTITLE "{CYRILLIC_ALBUM}"\n'
                'FILE "Cyrillic Album.flac" WAVE\n'
                + "".join(
                    f'  TRACK 0{number} AUDIO\n    TITLE "{title}"\n'
                    f'    PERFORMER "{CYRILLIC_ARTIST}"\n    INDEX 01 00:0{2 * (number - 1)}:00\n'
                    for number, title in enumerate(CYRILLIC_TITLES, start=1)
                ),
                encoding="cp1251",
            ),
        ),
        tuple(
            Expect(
                CUE_TRACK.format("Tagset Clover/Cyrillic Album/Cyrillic Album.cue", number),
                title=title,
                artists=(CYRILLIC_ARTIST,),
                albums=(CYRILLIC_ALBUM,),
            )
            for number, title in enumerate(CYRILLIC_TITLES, start=1)
        ),
    ),
    TagCase(
        "genre_with_nul",
        ("#7179",),
        (
            Audio(
                "Tagset Dahlia/Nul Genre Album/01 - Nul Genre.flac",
                {
                    "TITLE": "Nul Genre",
                    "ARTIST": "Tagset Dahlia",
                    "ALBUM": "Nul Genre Album",
                    "ALBUMARTIST": "Tagset Dahlia",
                    "TRACKNUMBER": "1",
                    "GENRE": "Tagset Wave\x00Tagset Core",
                },
            ),
        ),
        (
            Expect(
                "Tagset Dahlia/Nul Genre Album/01 - Nul Genre.flac",
                title="Nul Genre",
                genres=frozenset({"Tagset Wave", "Tagset Core"}),
            ),
        ),
    ),
    TagCase(
        "superscript_in_folder_name",
        ("#6245",),
        (
            Audio(
                "Tagset Flax/Collection 2002³/01 - Super Script.flac",
                {
                    "TITLE": "Super Script",
                    "ARTIST": "Tagset Flax",
                    "ALBUM": "Collection 2002³",
                    "ALBUMARTIST": "Tagset Flax",
                    "TRACKNUMBER": "1",
                },
            ),
        ),
        (
            Expect(
                "Tagset Flax/Collection 2002³/01 - Super Script.flac",
                title="Super Script",
                albums=("Collection 2002³",),
            ),
        ),
    ),
    TagCase(
        "embedded_lrc_lyrics",
        ("#5861",),
        (
            Audio(
                "Tagset Gorse/Lyric Album/01 - Stacked Times.flac",
                {
                    "TITLE": "Stacked Times",
                    "ARTIST": "Tagset Gorse",
                    "ALBUM": "Lyric Album",
                    "ALBUMARTIST": "Tagset Gorse",
                    "TRACKNUMBER": "1",
                    "LYRICS": LRC_RAW,
                },
            ),
        ),
        (
            Expect(
                "Tagset Gorse/Lyric Album/01 - Stacked Times.flac",
                title="Stacked Times",
                lyrics=True,
                lrc_lyrics=LRC_NORMALIZED,
            ),
        ),
    ),
)

CHANGES: tuple[Change, ...] = (
    # the folder no longer names the album, so the track moves to another library album
    Change(
        "album_retagged",
        ("#6813",),
        files=(
            Audio(
                "Tagset Heath/Edition Album/01 - Edition Track.flac",
                {
                    "TITLE": "Edition Track",
                    "ARTIST": "Tagset Heath",
                    "ALBUM": "Edition Album",
                    "ALBUMARTIST": "Tagset Heath",
                    "TRACKNUMBER": "1",
                },
            ),
        ),
        write=(
            Audio(
                "Tagset Heath/Edition Album/01 - Edition Track.flac",
                {
                    "TITLE": "Edition Track",
                    "ARTIST": "Tagset Heath",
                    "ALBUM": "Heath Reissue",
                    "ALBUMARTIST": "Tagset Heath",
                    "TRACKNUMBER": "1",
                },
            ),
        ),
        expect=(
            Expect(
                "Tagset Heath/Edition Album/01 - Edition Track.flac",
                title="Edition Track",
                albums=("Heath Reissue",),
            ),
        ),
    ),
    Change(
        "file_with_capitals_deleted",
        ("#6573",),
        files=(
            Audio(
                "Tagset Elder/Caps Album/01 - Loud Name.Mp3",
                {
                    "TIT2": "Loud Name",
                    "TPE1": "Tagset Elder",
                    "TALB": "Caps Album",
                    "TPE2": "Tagset Elder",
                    "TRCK": "1",
                },
            ),
        ),
        delete=("Tagset Elder/Caps Album/01 - Loud Name.Mp3",),
        absent=("Tagset Elder/Caps Album/01 - Loud Name.Mp3",),
    ),
)
