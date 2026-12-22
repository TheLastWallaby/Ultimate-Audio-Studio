"""Writing a song's title tag, so the name the user gives a song is the name shown for it everywhere.

The Library list, the player and car stereos all show the title stored inside the song, not its
file name. Renaming only the file therefore changed nothing the user could see.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import struct
import tempfile
from collections.abc import Iterator
from pathlib import Path

from tinytag import TinyTag, TinyTagException

from app.config import run_ffmpeg
from app.core.file_utils import fsync_file, replace_with_retry

logger = logging.getLogger(__name__)

# The copy is written under a name without an audio extension (so the Library never lists it), and
# FFmpeg picks its output format from the extension: each format is named here instead.
_MUXERS = {
    ".mp3": "mp3",
    ".m4a": "ipod",
    ".flac": "flac",
    ".ogg": "ogg",
    ".opus": "opus",
    ".wav": "wav",
    ".wma": "asf",
    ".aiff": "aiff",
    ".aif": "aiff",
}
# These formats keep their tags with the sound and not with the file, and their cover picture as a tag.
_OGG_MUXERS = ("ogg", "opus")
# The numbers these formats give to the kinds of picture tinytag names; any other kind is "other" (0).
_PICTURE_KINDS = {"front_cover": 3, "back_cover": 4, "media": 6}
# What a song must still have after its title was changed (when it had it before).
_KEPT_TAGS = ("artist", "albumartist", "album", "composer", "genre", "year", "track")
# Only the tags change, and the sound makes up nearly all of a song file: a copy much smaller than the
# song has lost some of it. (Durations are not compared: for an MP3 without a length header they are
# only estimated, and the copy gains such a header.)
_MIN_SIZE_RATIO = 0.9
# Copying streams reads the file once at disk speed: even a long song on a slow USB stick is quick.
_TIMEOUT_SEC = 120


class TitleWriteError(Exception):
    """The title could not be written. The song itself is unchanged."""


def can_write_title(song: str | Path) -> bool:
    """True for the formats whose title tag this module can write."""
    return Path(song).suffix.lower() in _MUXERS


def write_title(song: str | Path, title: str) -> None:
    """Store ``title`` as the title tag of ``song`` without touching its sound (worker threads only).

    FFmpeg copies the audio, the other tags and the cover picture into a new file next to the song,
    with the new title. The copy replaces the song only after it is checked: about as large as the
    song, and with the artist, album and picture the song had. Until then the song is untouched, so
    any failure leaves it exactly as it was. Raises ``TitleWriteError``.
    """
    song = Path(song)
    muxer = _MUXERS.get(song.suffix.lower())
    if muxer is None:
        raise TitleWriteError(f"Titles cannot be written into {song.suffix} files")
    # A ".partial" name of this process: a crash leaves it to remove_stale_work_files.
    work = song.with_name(f"{song.name}.{os.getpid()}.partial")
    try:
        before = _read_tags(song)
        with _tag_args(muxer, before) as tag_args:
            args = ["-y", "-i", str(song), *tag_args, "-metadata", f"title={title}"]
            if muxer in _OGG_MUXERS:
                args += ["-metadata:s:a:0", f"title={title}"]
            result = run_ffmpeg([*args, "-f", muxer, str(work)], timeout=_TIMEOUT_SEC)
        if result.returncode != 0:
            raise TitleWriteError(f"FFmpeg could not copy {song.name}: {str(result.stderr)[-300:]}")
        _check_copy(song, work, before)
        fsync_file(work)
        replace_with_retry(work, song)
    except OSError as err:
        raise TitleWriteError(f"{song.name} could not be updated: {err}") from err
    finally:
        with contextlib.suppress(OSError):  # gone after a successful swap
            work.unlink()


def _read_tags(song: Path) -> TinyTag | None:
    """The tags and pictures of ``song``; None when they cannot be read. Raises OSError."""
    try:
        return TinyTag.get(song, image=True)
    except (TinyTagException, ValueError) as err:
        logger.info("The tags of %s cannot be read: %s", song.name, err)
        return None


@contextlib.contextmanager
def _tag_args(muxer: str, tags: TinyTag | None) -> Iterator[list[str]]:
    """The FFmpeg arguments that copy the sound, every tag and the pictures for ``muxer``."""
    if muxer not in _OGG_MUXERS:
        args = ["-map", "0:a", "-map", "0:v?", "-c", "copy", "-map_metadata", "0"]
        if muxer in ("mp3", "aiff"):
            args += ["-id3v2_version", "3"]
        if muxer == "aiff":
            args += ["-write_id3v2", "1"]  # without it, an AIFF keeps its title only
        yield args
        return
    # FFmpeg cannot write a picture stream into these formats, so the pictures are handed over as
    # the tag they are stored in. That is far too long for a command line, hence the file.
    with tempfile.TemporaryDirectory(prefix="uas-tags-") as folder:
        pictures = Path(folder) / "pictures.txt"
        lines = [f"METADATA_BLOCK_PICTURE={_escaped(picture)}\n" for picture in _picture_tags(tags)]
        pictures.write_text(";FFMETADATA1\n" + "".join(lines), encoding="utf-8")
        yield [
            *("-f", "ffmetadata", "-i", str(pictures), "-map", "0:a", "-c", "copy", "-map_metadata", "-1"),
            *("-map_metadata:s:a:0", "0:s:a:0", "-map_metadata:s:a:0", "1:g"),
        ]


def _picture_tags(tags: TinyTag | None) -> list[str]:
    """The pictures in ``tags`` as Ogg stores them: FLAC picture blocks in base64."""
    if tags is None:
        return []
    blocks = []
    for kind, images in tags.images.as_dict().items():
        for image in images:
            mime = (image.mime_type or "image/jpeg").encode("ascii", "replace")
            text = (image.description or "").encode()
            blocks.append(
                struct.pack(">II", _PICTURE_KINDS.get(kind, 0), len(mime))
                + mime
                + struct.pack(">I", len(text))
                + text
                + bytes(16)  # width, height, depth and colours: 0 means "look in the picture"
                + struct.pack(">I", len(image.data))
                + image.data
            )
    return [base64.b64encode(block).decode("ascii") for block in blocks]


def _escaped(value: str) -> str:
    """``value`` with the characters that are special in an FFmpeg metadata file escaped."""
    return "".join(f"\\{char}" if char in "=;#\\\n" else char for char in value)


def _check_copy(song: Path, copy: Path, before: TinyTag | None) -> None:
    """Raise ``TitleWriteError`` unless ``copy`` holds all of ``song``'s sound, tags and pictures."""
    copy_size = copy.stat().st_size if copy.is_file() else 0
    if copy_size == 0 or copy_size < song.stat().st_size * _MIN_SIZE_RATIO:
        raise TitleWriteError(f"The new copy of {song.name} came out too small ({copy_size} bytes)")
    if before is None:
        return
    after = _read_tags(copy)
    lost = [name for name in _KEPT_TAGS if getattr(before, name) and not getattr(after, name, None)]
    if before.images.any is not None and (after is None or after.images.any is None):
        lost.append("picture")
    if lost:
        raise TitleWriteError(f"The new copy of {song.name} lost its {', '.join(lost)}")
