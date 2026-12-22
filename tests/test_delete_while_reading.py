"""A song can be deleted while the app is still reading it (waveform, conversion)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import ffmpeg_path, is_valid_binary
from app.core import audio_engine
from app.core.audio_engine import AudioEngine
from app.core.cache_manager import cache_mgr
from app.core.process_utils import CancelToken, ProcessResult, run_ffmpeg
from app.main import UltimateAudioStudio
from app.ui.features import library

needs_ffmpeg = pytest.mark.skipif(not is_valid_binary(ffmpeg_path), reason="needs a working ffmpeg")


def _pump(window: UltimateAudioStudio, until: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not until() and time.monotonic() < deadline:
        window.root.update()
        time.sleep(0.01)
    assert until()


def _show(window: UltimateAudioStudio, *songs: Path) -> None:
    """Show the songs' folder with every song selected; their details are known, so nothing reads them."""
    window.library_folder = str(songs[0].parent)
    for song in songs:
        details = {"title": song.stem, "artist": "", "duration": 5.0}
        cache_mgr.set_metadata(window._library_row_path(song.name), details)
        window.playlists[window.active_playlist_name].append(window._library_row_path(song.name))
    window.refresh_library()
    window.listbox_lib.selection_set(0, "end")


def _delete(window: UltimateAudioStudio) -> None:
    with patch("app.ui.dialogs.ask_yes_no", return_value=True):
        window.delete_library_file()


def _songs(folder: Path, *names: str) -> list[Path]:
    folder.mkdir()
    for name in names:
        (folder / name).write_bytes(b"ID3" + bytes(64))
    return [folder / name for name in names]


def test_a_song_in_use_for_a_moment_is_deleted_with_the_others(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    busy, free = _songs(tmp_path / "lib", "busy.mp3", "free.mp3")
    _show(studio, busy, free)

    with busy.open("rb"):
        _delete(studio)
        assert busy.exists()
        assert not free.exists()
        studio.delete_library_file()  # a second click meanwhile does nothing
    _pump(studio, lambda: not studio._deleting_songs)

    assert not busy.exists()
    assert studio.library_files == []
    assert "2 songs" in studio.status.cget("text")
    studio._on_undo_click()  # one Undo brings both back
    assert busy.exists() and free.exists()
    assert len(studio.playlist_files) == 2


def test_a_song_that_stays_in_use_is_reported_and_kept(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    (busy,) = _songs(tmp_path / "lib", "busy.mp3")
    _show(studio, busy)

    with (
        busy.open("rb"),
        patch.object(library, "DELETE_RETRY_MS", 1),
        patch.object(library, "show_error") as error,
    ):
        _delete(studio)
        _pump(studio, lambda: not studio._deleting_songs)

    assert "busy.mp3" in error.call_args[0][2]
    assert studio.library_files == ["busy.mp3"]
    assert len(studio.playlist_files) == 1
    assert [p.name for p in busy.parent.rglob("*") if p.is_file()] == ["busy.mp3"]  # no second copy
    assert not studio.btn_undo.winfo_manager()


@needs_ffmpeg
def test_a_long_song_is_deleted_while_its_waveform_is_read(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    song = tmp_path / "lib" / "long.wav"
    song.parent.mkdir()
    args = ["-y", "-f", "lavfi", "-i", "sine=duration=2400", "-ar", "44100", "-ac", "2", str(song)]
    assert run_ffmpeg(args, timeout=60).returncode == 0
    _show(studio, song)
    studio._load_track_ui(studio._library_row_path(song.name), song.name)
    _pump(studio, lambda: studio._active_waveform_proc is not None)

    _delete(studio)
    _pump(studio, lambda: not studio._deleting_songs)

    assert not song.exists()
    studio._on_undo_click()
    assert song.exists()


def test_a_conversion_is_stopped_so_the_song_is_free(tmp_path: Path) -> None:
    song = tmp_path / "song.m4a"
    song.write_bytes(bytes(100))
    engine = AudioEngine()
    started = threading.Event()

    def _slow(args: list[str], timeout: int = 60, cancel_event: CancelToken | None = None) -> ProcessResult:
        started.set()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return ProcessResult(-1, "", "stopped")
            time.sleep(0.01)
        return ProcessResult(0, "", "")

    prepared: list[bool] = []
    with patch.object(audio_engine, "run_ffmpeg", side_effect=_slow):
        worker = threading.Thread(target=lambda: prepared.append(engine.prepare_for_playback(str(song))))
        worker.start()
        assert started.wait(5)
        engine.stop_converting(str(song).upper())  # Windows ignores the case of a path
        worker.join(5)

    assert prepared == [False]
    engine.stop_converting(str(song))  # nothing is running any more: harmless
