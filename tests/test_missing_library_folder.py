"""A Library folder that disappears is reported, not quietly replaced with an empty one."""

from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

from app.controllers.library_controller import ImportResult, LibraryController
from app.core.cache_manager import cache_mgr
from app.main import UltimateAudioStudio


def _pump(window: UltimateAudioStudio, seconds: float = 5.0) -> None:
    """Run the window until the Library watcher has reported what it found."""
    deadline = time.monotonic() + seconds
    while window._library_scan_running and time.monotonic() < deadline:
        window.root.update()
        time.sleep(0.01)


def test_looking_for_songs_never_creates_the_folder(tmp_path: Path) -> None:
    gone = tmp_path / "Music" / "gone"

    assert LibraryController(None).scan_files(gone) == []
    assert not gone.parent.exists()


def test_the_window_says_that_the_folder_is_gone_and_that_it_is_back(
    studio: UltimateAudioStudio, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    (library / "Song.mp3").write_bytes(b"ID3" + bytes(64))
    studio.library_folder = str(library)
    # Known details mean no background reader opens the song, which would keep the folder in use.
    cache_mgr.set_metadata(studio._library_row_path("Song.mp3"), {"title": "Song", "artist": "", "duration": 5.0})
    studio.refresh_library()
    _pump(studio)

    shutil.rmtree(library)
    studio._watch_library()
    _pump(studio)

    assert studio._library_unreachable
    assert not library.exists()
    assert "cannot be found" in studio.lbl_lib_empty.cget("text")

    library.mkdir()
    (library / "Song.mp3").write_bytes(b"ID3" + bytes(64))
    studio._watch_library()
    _pump(studio)

    assert not studio._library_unreachable
    assert studio.library_files == ["Song.mp3"]


def test_adding_songs_makes_a_deleted_folder_again(tmp_path: Path) -> None:
    song = tmp_path / "Song.mp3"
    song.write_bytes(b"ID3" + bytes(64))
    done = threading.Event()
    results: list[ImportResult] = []

    def _on_done(result: ImportResult) -> None:
        results.append(result)
        done.set()

    planned = [(str(song), str(tmp_path / "library" / "Song.mp3"))]
    LibraryController(None).import_external_files(planned, None, _on_done)

    assert done.wait(10)
    assert results == [ImportResult(copied=("Song.mp3",))]
