"""A song can be renamed while the app is still reading it (waveform, conversion)."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.config import ffmpeg_path, is_valid_binary
from app.core.metadata import read_track_metadata
from app.core.process_utils import run_ffmpeg
from app.main import UltimateAudioStudio
from app.ui.dialogs import TextAnswer
from app.ui.features import library

needs_ffmpeg = pytest.mark.skipif(not is_valid_binary(ffmpeg_path), reason="needs a working ffmpeg")


def _pump(window: UltimateAudioStudio, until: Callable[[], bool], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not until() and time.monotonic() < deadline:
        window.root.update()
        time.sleep(0.01)
    assert until()


def _wait_until_ffmpeg_reads(window: UltimateAudioStudio, song: Path) -> None:
    """Wait until the song has stayed open for a while: its tags are read too, but only for a moment."""
    times_open = 0
    deadline = time.monotonic() + 15
    while times_open < 10 and time.monotonic() < deadline:
        window.root.update()
        time.sleep(0.02)
        try:
            song.rename(song)  # Windows refuses even this while a program holds the song open
            times_open = 0
        except PermissionError:
            times_open += 1
    assert times_open == 10


def _load(window: UltimateAudioStudio, song: Path) -> None:
    """Show the song's folder with the song selected and in the player."""
    window.library_folder = str(song.parent)
    window.refresh_library()
    window.listbox_lib.selection_set(window.visible_files.index(song.name))
    window._load_track_ui(window._library_row_path(song.name), song.name)


def _rename(window: UltimateAudioStudio, name: str) -> None:
    with patch("app.ui.dialogs.ask_text", return_value=TextAnswer(name)):
        window.rename_library_file()


@pytest.fixture
def long_song(tmp_path: Path) -> Path:
    """A 40-minute WAV titled "Old": reading its waveform takes far longer than a rename is tried."""
    song = tmp_path / "lib" / "Old.wav"
    song.parent.mkdir()
    source = ["-y", "-f", "lavfi", "-i", "sine=duration=2400", "-ar", "44100", "-ac", "2"]
    assert run_ffmpeg([*source, "-metadata", "title=Old", str(song)], timeout=60).returncode == 0
    return song


@needs_ffmpeg
@pytest.mark.parametrize("name", ["New", "Old"])
def test_a_song_is_renamed_while_its_waveform_is_read(studio: UltimateAudioStudio, long_song: Path, name: str) -> None:
    if name == "Old":  # the file keeps its name; only the title inside it changes to that name
        renamed = long_song.with_name("Shown differently.wav")
        long_song.rename(renamed)
        long_song, name = renamed, renamed.stem
    _load(studio, long_song)
    _wait_until_ffmpeg_reads(studio, long_song)

    with patch.object(library, "show_friendly_error") as error:
        _rename(studio, name)
        song = long_song.with_name(f"{name}.wav")
        _pump(studio, lambda: error.called or (song.exists() and studio._replacing_song is None))

    error.assert_not_called()
    assert [p.name for p in song.parent.iterdir()] == [song.name]
    assert read_track_metadata(str(song)).title == name
    assert studio.selected_file_path is not None and Path(studio.selected_file_path).name == song.name
    assert studio._waveform_loading  # the player reads the renamed song from the start


def test_the_waveform_is_read_again_when_the_rename_fails(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    song = tmp_path / "lib" / "Old.mp3"
    song.parent.mkdir()
    song.write_bytes(b"ID3" + bytes(64))
    _load(studio, song)
    refused = PermissionError(13, "Permission denied")

    with (
        patch.object(library, "show_friendly_error") as error,
        patch.object(studio.library_ctrl, "rename_file", side_effect=refused),
        patch.object(studio, "_load_waveform") as waveform,
    ):
        _rename(studio, "New")

    error.assert_called_once()
    assert song.exists()
    waveform.assert_called_once_with(studio.selected_file_path)


def test_only_the_renamed_song_is_let_go_of(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    """The song in the player keeps playing and keeps its waveform when another one is renamed."""
    folder = tmp_path / "lib"
    folder.mkdir()
    for name in ("Playing.mp3", "Other.m4a"):
        (folder / name).write_bytes(bytes(64))
    _load(studio, folder / "Playing.mp3")
    studio.listbox_lib.selection_clear(0, "end")
    studio.listbox_lib.selection_set(studio.visible_files.index("Other.m4a"))

    with (
        patch.object(studio, "stop_audio") as stop,
        patch.object(studio, "_stop_waveform_analysis") as stop_waveform,
        patch.object(studio.audio_engine, "stop_converting") as stop_converting,
        patch.object(studio, "_write_song_title", MagicMock()),
    ):
        _rename(studio, "Renamed")

    stop.assert_not_called()
    stop_waveform.assert_not_called()
    assert Path(stop_converting.call_args.args[0]).name == "Other.m4a"
    assert (folder / "Renamed.m4a").exists()
