"""Renaming a song changes its title and nothing else: artist, album and cover picture stay.

Ogg and Opus songs lost their artist and album (and could not be renamed at all with a cover picture
inside), and AIFF songs lost everything but the title.
"""

from __future__ import annotations

import base64
import struct
from pathlib import Path
from unittest.mock import patch

import pytest
from tinytag import TinyTag

from app.config import ffmpeg_path, is_valid_binary
from app.core.process_utils import ProcessResult, run_ffmpeg
from app.services import tagger
from app.services.tagger import TitleWriteError, write_title

needs_ffmpeg = pytest.mark.skipif(not is_valid_binary(ffmpeg_path), reason="needs a working ffmpeg")

CODECS = {
    ".mp3": "libmp3lame",
    ".m4a": "aac",
    ".flac": "flac",
    ".ogg": "libvorbis",
    ".opus": "libopus",
    ".wav": "pcm_s16le",
    ".wma": "wmav2",
    ".aiff": "pcm_s16be",
}
WITH_COVER = (".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aiff")
TAGS = {"title": "Old", "artist": "Ann", "album": "Hits"}


def _ffmpeg(*args: str) -> None:
    result = run_ffmpeg(["-y", *args], timeout=60)
    assert result.returncode == 0, result.stderr


def _cover(folder: Path) -> Path:
    cover = folder / "cover.jpg"
    _ffmpeg("-f", "lavfi", "-i", "testsrc=s=64x64", "-frames:v", "1", "-update", "1", str(cover))
    return cover


def _song(folder: Path, ext: str, cover: Path | None = None) -> Path:
    song = folder / f"song{ext}"
    sound = ["-f", "lavfi", "-i", "sine=duration=2"]
    tags = [part for name, value in TAGS.items() for part in ("-metadata", f"{name}={value}")]
    id3 = ["-write_id3v2", "1"] if ext == ".aiff" else []
    if cover is None:
        _ffmpeg(*sound, "-c:a", CODECS[ext], *tags, *id3, str(song))
    elif ext in (".ogg", ".opus"):
        data = cover.read_bytes()
        block = struct.pack(">II", 3, 10) + b"image/jpeg" + bytes(20) + struct.pack(">I", len(data)) + data
        picture = "METADATA_BLOCK_PICTURE=" + base64.b64encode(block).decode()
        _ffmpeg(*sound, "-c:a", CODECS[ext], *tags, "-metadata", picture, str(song))
    else:
        picture_args = ["-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic"]
        _ffmpeg(*sound, "-i", str(cover), *picture_args, "-c:a", CODECS[ext], *tags, *id3, str(song))
    return song


@needs_ffmpeg
@pytest.mark.parametrize("ext", CODECS)
def test_a_new_title_keeps_the_other_tags(tmp_path: Path, ext: str) -> None:
    song = _song(tmp_path, ext)

    write_title(song, "Größe = 1; #2")

    tag = TinyTag.get(song)
    assert (tag.title, tag.artist, tag.album) == ("Größe = 1; #2", "Ann", "Hits")
    assert [p.name for p in tmp_path.iterdir()] == [song.name]


@needs_ffmpeg
@pytest.mark.parametrize("ext", WITH_COVER)
def test_a_new_title_keeps_the_cover_picture(tmp_path: Path, ext: str) -> None:
    cover = _cover(tmp_path)
    song = _song(tmp_path, ext, cover)

    write_title(song, "New")

    tag = TinyTag.get(song, image=True)
    assert (tag.title, tag.artist, tag.album) == ("New", "Ann", "Hits")
    assert tag.images.any is not None
    assert tag.images.any.data == cover.read_bytes()


@needs_ffmpeg
def test_a_copy_that_lost_the_artist_never_replaces_the_song(tmp_path: Path) -> None:
    song = _song(tmp_path, ".mp3")
    original = song.read_bytes()
    bare = tmp_path / "bare.mp3"
    _ffmpeg("-i", str(song), "-map_metadata", "-1", "-metadata", "title=New", "-c", "copy", str(bare))

    def _loses_tags(args: list[str], timeout: int = 60) -> ProcessResult:
        Path(args[-1]).write_bytes(bare.read_bytes())
        return ProcessResult(returncode=0, stdout="", stderr="")

    with patch.object(tagger, "run_ffmpeg", side_effect=_loses_tags), pytest.raises(TitleWriteError, match="artist"):
        write_title(song, "New")

    assert song.read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bare.mp3", "song.mp3"]
