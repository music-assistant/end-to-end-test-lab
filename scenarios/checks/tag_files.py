"""Writes the files of the tag test set: a short tone per container, tagged exactly with mutagen."""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path
from typing import Any

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TXXX, UFID, USLT, Encoding, Frame, Frames
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.wave import WAVE

from scenarios.checks.tag_set import ID3V23, Audio, TagValue, Text

# ffmpeg muxer and encoder per lowercase extension; named, since ffmpeg guesses neither from .Mp3
FORMATS = {
    ".flac": ("flac", "flac"),
    ".mp3": ("mp3", "libmp3lame"),
    ".m4a": ("ipod", "aac"),
    ".ogg": ("ogg", "libvorbis"),
    ".opus": ("opus", "libopus"),
    ".wav": ("wav", "pcm_s16le"),
}
ID3_EXTENSIONS = (".mp3", ".wav")
RATE = 48000
TONE_HZ = 440
COVER_PX = 64
COVER_MIME = "image/jpeg"
# the front cover, in the picture types of ID3 and FLAC alike
FRONT_COVER = 3
TXXX_PREFIX = "TXXX:"
UFID_PREFIX = "UFID:"
LYRICS_FRAME = "USLT"
LYRICS_LANGUAGE = "eng"
NUMBER_ATOMS = ("trkn", "disk")
FREEFORM_PREFIX = "----:"
PICTURE_FIELD = "METADATA_BLOCK_PICTURE"


def cover_jpeg() -> bytes:
    """Return a small JPEG to embed as cover art."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi"]
    cmd += ["-i", f"color=c=teal:s={COVER_PX}x{COVER_PX}", "-frames:v", "1"]
    cmd += ["-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"]
    return subprocess.run(cmd, capture_output=True, check=True).stdout


def write(folder: Path, file: Audio | Text, cover: bytes) -> None:
    """Write one file of the set below `folder`, replacing it; `cover` is the JPEG it may embed."""
    dest = folder / file.path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(file, Text):
        dest.write_bytes(file.text.encode(file.encoding))
        return
    _encode(dest, file.seconds)
    if not file.tags and not file.cover:
        return
    extension = dest.suffix.lower()
    if extension in ID3_EXTENSIONS:
        _tag_id3(dest, file, cover)
    elif extension == ".m4a":
        _tag_mp4(dest, file, cover)
    else:
        _tag_vorbis(dest, file, cover)


def _encode(dest: Path, seconds: float) -> None:
    """Encode a stereo tone of `seconds` into dest, without any tag."""
    muxer, encoder = FORMATS[dest.suffix.lower()]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi"]
    cmd += ["-i", f"sine=frequency={TONE_HZ}:sample_rate={RATE}:duration={seconds}"]
    # bitexact leaves out the encoder tag a muxer adds by itself
    cmd += ["-ac", "2", "-c:a", encoder, "-map_metadata", "-1", "-fflags", "+bitexact"]
    cmd += ["-f", muxer, str(dest)]
    subprocess.run(cmd, check=True)
    audio = mutagen.File(dest)
    if audio is not None and audio.tags is not None:
        audio.delete()


def _tag_id3(dest: Path, file: Audio, cover: bytes) -> None:
    """Tag an MP3 or WAV with ID3 frames of the file's ID3v2 version, and ID3v1 if asked."""
    encoding = Encoding.UTF16 if file.id3 == ID3V23 else Encoding.UTF8
    frames = [_id3_frame(key, value, encoding) for key, value in file.tags.items()]
    if file.cover:
        frames.append(
            APIC(encoding=Encoding.LATIN1, mime=COVER_MIME, type=FRONT_COVER, desc="", data=cover)
        )
    # v23_sep None writes a multi-value frame NUL-separated in ID3v2.3 too, as the data says
    if dest.suffix.lower() == ".wav":
        wave = WAVE(dest)
        wave.add_tags()
        for frame in frames:
            wave.tags.add(frame)
        wave.save(v2_version=file.id3, v23_sep=None)
        return
    tags = ID3()
    for frame in frames:
        tags.add(frame)
    tags.save(dest, v1=2 if file.id3v1 else 0, v2_version=file.id3, v23_sep=None)


def _id3_frame(key: str, value: TagValue, encoding: Encoding) -> Frame:
    """Return the ID3 frame of one tag."""
    values = list(_values(value))
    if key.startswith(TXXX_PREFIX):
        return TXXX(encoding=encoding, desc=key.removeprefix(TXXX_PREFIX), text=values)
    if key.startswith(UFID_PREFIX):
        return UFID(owner=key.removeprefix(UFID_PREFIX), data=values[0].encode())
    if key == LYRICS_FRAME:
        return USLT(encoding=encoding, lang=LYRICS_LANGUAGE, desc="", text=values[0])
    frame: Frame = Frames[key](encoding=encoding, text=values)
    return frame


def _tag_vorbis(dest: Path, file: Audio, cover: bytes) -> None:
    """Tag a FLAC, Ogg Vorbis or Opus file with Vorbis comments, a tuple as repeated fields."""
    audio = mutagen.File(dest)
    if audio.tags is None:
        audio.add_tags()
    for key, value in file.tags.items():
        audio[key] = list(_values(value))
    if file.cover:
        picture = _picture(cover)
        if isinstance(audio, FLAC):
            audio.add_picture(picture)
        else:
            audio[PICTURE_FIELD] = [base64.b64encode(picture.write()).decode("ascii")]
    audio.save()


def _tag_mp4(dest: Path, file: Audio, cover: bytes) -> None:
    """Tag an M4A with atoms: `trkn` and `disk` from "4/19", `----:` atoms as free-form."""
    audio = MP4(dest)
    if audio.tags is None:
        audio.add_tags()
    for key, value in file.tags.items():
        audio[key] = _mp4_values(key, value)
    if file.cover:
        audio["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def _mp4_values(key: str, value: TagValue) -> list[Any]:
    """Return the values of one MP4 atom."""
    values = _values(value)
    if key in NUMBER_ATOMS:
        return [tuple(int(part) for part in item.split("/")) for item in values]
    if key.startswith(FREEFORM_PREFIX):
        return [MP4FreeForm(item.encode()) for item in values]
    return list(values)


def _picture(cover: bytes) -> Picture:
    """Return the cover as a FLAC picture block, as FLAC and Ogg files embed it."""
    picture = Picture()
    picture.type = FRONT_COVER
    picture.mime = COVER_MIME
    picture.width = picture.height = COVER_PX
    picture.depth = 24
    picture.data = cover
    return picture


def _values(value: TagValue) -> tuple[str, ...]:
    """Return the values of a tag: one for a string, each of a tuple."""
    return (value,) if isinstance(value, str) else value
