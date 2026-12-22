"""An MP3 made from an Ogg or Opus song has the song's title, artist, album and cover picture.

These formats keep their tags with the sound and not with the file, and only the file's were copied.
"""

from __future__ import annotations

import base64
import struct
from pathlib import Path

import pytest
from tinytag import TinyTag

from app.config import ffmpeg_path, is_valid_binary
from app.core.process_utils import run_ffmpeg
from app.services import exporter
from app.services.clipper import clip_audio_worker
from app.services.exporter import ExportReport
from app.services.ffmpeg_args import mp3_audio_only_args, mp3_output_args

needs_ffmpeg = pytest.mark.skipif(not is_valid_binary(ffmpeg_path), reason="needs a working ffmpeg")

CODECS = {".ogg": "libvorbis", ".opus": "libopus"}


def _ffmpeg(*args: str) -> None:
    result = run_ffmpeg(["-y", *args], timeout=60)
    assert result.returncode == 0, result.stderr


def _song(folder: Path, ext: str, cover: bytes | None = None) -> Path:
    song = folder / f"file name{ext}"
    details = {"title": "Größe", "artist": "Ann", "album": "Hits", "track": "3"}
    if cover:
        block = struct.pack(">II", 3, 10) + b"image/jpeg" + bytes(20) + struct.pack(">I", len(cover)) + cover
        details["METADATA_BLOCK_PICTURE"] = base64.b64encode(block).decode()
    tags = [part for name, value in details.items() for part in ("-metadata", f"{name}={value}")]
    _ffmpeg("-f", "lavfi", "-i", "sine=duration=4", "-c:a", CODECS[ext], *tags, str(song))
    return song


def _details(path: Path) -> tuple[str | None, str | None, str | None, int | None]:
    tag = TinyTag.get(path)
    return tag.title, tag.artist, tag.album, tag.track


@needs_ffmpeg
@pytest.mark.parametrize("normalize", [False, True])
@pytest.mark.parametrize("ext", CODECS)
def test_an_exported_song_keeps_its_details(tmp_path: Path, ext: str, normalize: bool) -> None:
    song = _song(tmp_path, ext)
    drive = tmp_path / "drive"
    reports: list[ExportReport] = []

    exporter.usb_export_worker(str(drive), "Trip", [str(song)], normalize=normalize, on_success=reports.append)

    assert reports[0].exported == 1
    (made,) = drive.glob("*.mp3")
    assert _details(made) == ("Größe", "Ann", "Hits", 3)


@needs_ffmpeg
@pytest.mark.parametrize("ext", CODECS)
def test_an_exported_song_keeps_its_cover_picture(tmp_path: Path, ext: str) -> None:
    picture = tmp_path / "cover.jpg"
    _ffmpeg("-f", "lavfi", "-i", "testsrc=s=64x64", "-frames:v", "1", "-update", "1", str(picture))
    song = _song(tmp_path, ext, picture.read_bytes())
    drive = tmp_path / "drive"

    exporter.usb_export_worker(str(drive), "Trip", [str(song)], normalize=False, on_success=lambda _report: None)

    (made,) = drive.glob("*.mp3")
    assert _details(made) == ("Größe", "Ann", "Hits", 3)
    image = TinyTag.get(made, image=True).images.any
    assert image is not None and image.data == picture.read_bytes()
    assert b"METADATA_BLOCK_PICTURE" not in made.read_bytes()  # the picture is not in it twice


@needs_ffmpeg
@pytest.mark.parametrize("ext", CODECS)
def test_a_saved_clip_keeps_the_artist_under_its_own_title(tmp_path: Path, ext: str) -> None:
    song = _song(tmp_path, ext)
    clip = tmp_path / "Ringtone.mp3"
    errors: list[str] = []

    clip_audio_worker(song, 1.0, 3.0, clip, on_error=errors.append, title="Ringtone")

    assert errors == []
    assert _details(clip) == ("Ringtone", "Ann", "Hits", 3)


@pytest.mark.parametrize("name", ["song.m4a", "song.mp3", "song.wma"])
def test_other_formats_do_not_pass_on_technical_details(name: str) -> None:
    for args in (mp3_output_args(name), mp3_audio_only_args(Path(name))):
        assert args[args.index("-map_metadata") + 1] == "0"
        assert "-map_metadata:g" not in args
    assert "-map_metadata:g" in mp3_audio_only_args("SONG.OGG")  # the last try keeps the tags too
