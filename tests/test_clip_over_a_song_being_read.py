"""A clip can replace its song, and the original can come back, while the app still reads the song."""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.config import ffmpeg_path, is_valid_binary
from app.core.process_utils import run_ffmpeg
from app.main import UltimateAudioStudio
from app.services.clipper import original_backup_path, restore_original
from app.ui.features import clip_editor

needs_ffmpeg = pytest.mark.skipif(not is_valid_binary(ffmpeg_path), reason="needs a working ffmpeg")


def _pump(window: UltimateAudioStudio, until: Callable[[], bool], timeout: float = 20.0) -> None:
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


@pytest.fixture
def error() -> Iterator[MagicMock]:
    """The error dialog; nothing reaches the real Recycle Bin."""
    with (
        patch.object(clip_editor, "show_friendly_error") as shown,
        patch("app.services.clipper._send2trash", lambda path: Path(path).unlink()),
        patch("app.ui.dialogs.ask_yes_no", return_value=True),
    ):
        yield shown


@pytest.fixture
def reading(studio: UltimateAudioStudio, tmp_path: Path) -> Path:
    """A two-hour MP3 in the player; its waveform is being read, which takes seconds."""
    song = tmp_path / "lib" / "Long.mp3"
    song.parent.mkdir()
    sound = ["-f", "lavfi", "-i", "sine=duration=60", "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "64k"]
    minute = tmp_path / "minute.mp3"
    assert run_ffmpeg(["-y", *sound, str(minute)], timeout=60).returncode == 0
    joined = ["-y", "-stream_loop", "119", "-i", str(minute), "-c", "copy", str(song)]
    assert run_ffmpeg(joined, timeout=60).returncode == 0
    studio.library_folder = str(song.parent)
    studio.refresh_library()
    studio._load_track_ui(studio._library_row_path(song.name), song.name)
    _wait_until_ffmpeg_reads(studio, song)
    return song


@needs_ffmpeg
def test_a_clip_replaces_the_song_that_is_being_read(
    studio: UltimateAudioStudio, reading: Path, error: MagicMock
) -> None:
    size = reading.stat().st_size
    studio.clip_start_sec, studio.clip_end_sec = 0.0, 2.0
    with patch.object(studio, "_ask_clip_target", return_value=(Path(str(studio.selected_file_path)), "")):
        studio.save_clip()
        _pump(studio, lambda: not studio._saving_clip)

    error.assert_not_called()
    assert 0 < reading.stat().st_size < size / 100
    assert Path(original_backup_path(str(reading))).stat().st_size == size


@needs_ffmpeg
def test_the_original_comes_back_while_the_clip_is_being_read(
    studio: UltimateAudioStudio, reading: Path, error: MagicMock
) -> None:
    backup = Path(original_backup_path(str(reading)))
    shutil.copy2(reading.with_name("..") / "minute.mp3", backup)
    original = backup.read_bytes()

    studio.restore_original_song()
    _pump(studio, lambda: not studio._restoring_original)

    error.assert_not_called()
    assert reading.read_bytes() == original
    assert not backup.exists()


def test_the_waveform_is_read_again_when_nothing_was_changed(
    studio: UltimateAudioStudio, tmp_path: Path, error: MagicMock
) -> None:
    song = tmp_path / "Song.mp3"
    song.write_bytes(b"ID3" + bytes(64))
    studio._load_track_ui(str(song), song.name)

    with patch.object(studio, "_load_waveform") as waveform:
        studio._replacing_song = str(song)
        studio._save_error("disk full")
        waveform.assert_called_once_with(str(song))

        studio._restore_finished(str(song), OSError("disk full"))
        assert waveform.call_count == 2

        studio._save_error("disk full")  # a clip saved as a new song: this one was never let go of
        studio._restore_finished(str(tmp_path / "Another.mp3"), OSError("disk full"))
        assert waveform.call_count == 2
    assert error.call_count == 4


@pytest.mark.parametrize(("refusals", "restored"), [(2, True), (99, False)])
def test_restoring_waits_a_moment_for_the_song_to_be_free(tmp_path: Path, refusals: int, restored: bool) -> None:
    song = tmp_path / "Song.mp3"
    backup = Path(original_backup_path(str(song)))
    song.write_bytes(b"trimmed")
    backup.write_bytes(b"original")
    left = [PermissionError(13, "in use")] * refusals

    def _recycle(path: str) -> None:
        if left:
            raise left.pop()
        Path(path).unlink()

    with patch("app.services.clipper._send2trash", _recycle), patch("app.services.clipper.time.sleep"):
        if restored:
            restore_original(song)
        else:
            with pytest.raises(PermissionError):
                restore_original(song)

    assert song.read_bytes() == (b"original" if restored else b"trimmed")
    assert backup.exists() is not restored  # still there to try again
    assert not list(tmp_path.glob("*.restoring"))
