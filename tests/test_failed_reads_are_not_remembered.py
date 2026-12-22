"""A song whose details could not be read once is read again, instead of staying blank for good."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from tinytag import TinyTag

from app.core import metadata
from app.core.cache_manager import cache_mgr
from app.main import UltimateAudioStudio
from app.models import TrackMetadata
from app.ui.features import library
from app.ui.features.library import read_song_row

REAL = TrackMetadata(title="Moon River", artist="Ann", duration=61.0)


def _song(folder: Path) -> str:
    song = folder / "song.mp3"
    song.write_bytes(b"ID3" + bytes(64))
    return str(song)


def test_a_song_in_use_shows_its_details_once_it_is_free(tmp_path: Path) -> None:
    song = _song(tmp_path)

    with patch.object(TinyTag, "get", side_effect=PermissionError(13, "in use")):
        assert read_song_row(song).text == "song"
    with patch.object(library, "read_track_metadata", return_value=REAL):
        assert read_song_row(song).text == "Moon River — Ann [01:01]"
    assert cache_mgr.get_metadata(song) == REAL.to_dict()


def test_a_song_that_cannot_be_opened_is_not_probed(tmp_path: Path) -> None:
    with (
        patch.object(TinyTag, "get", side_effect=PermissionError(13, "in use")),
        patch.object(metadata, "probe_audio_duration") as probe,
    ):
        assert not metadata.read_track_metadata(_song(tmp_path)).opened
    probe.assert_not_called()


def test_a_damaged_song_is_read_only_once(tmp_path: Path) -> None:
    song = _song(tmp_path)

    with patch.object(metadata, "probe_audio_duration", return_value=0.0) as probe:
        assert read_song_row(song).text == "song"
        assert read_song_row(song).text == "song"

    assert probe.call_count == 1  # measuring can take seconds: never again at every look at the list


def test_a_length_that_could_not_be_measured_is_measured_again(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    song = _song(tmp_path)

    with patch.object(library, "read_track_metadata", return_value=TrackMetadata(title="Moon River")):
        read_song_row(song)
        assert studio._cached_duration(song) == 0.0
    with patch.object(library, "read_track_metadata", return_value=REAL):
        assert studio._cached_duration(song) == 61.0
    assert studio._cached_duration(song) == 61.0
