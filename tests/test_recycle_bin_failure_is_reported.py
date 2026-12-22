"""A deleted song that the Recycle Bin does not take comes back, and the user is told why."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.controllers.library_controller import LibraryController
from app.core.cache_manager import cache_mgr
from app.main import UltimateAudioStudio

RECYCLE = "app.controllers.library_controller._send2trash"


def _song(folder: Path, name: str, data: bytes = b"old") -> Path:
    song = folder / name
    song.write_bytes(data)
    return song


def _refuse(names: set[str]) -> MagicMock:
    """A Recycle Bin that does not take the songs in ``names``."""

    def _recycle(path: str) -> None:
        if Path(path).name in names:
            raise OSError("the Recycle Bin is full")
        Path(path).unlink()

    return MagicMock(side_effect=_recycle)


def test_only_the_songs_that_came_back_are_reported(tmp_path: Path) -> None:
    songs = [str(_song(tmp_path, name)) for name in ("a.mp3", "b.mp3")]
    library = LibraryController(None)
    library.on_not_recycled = MagicMock()
    library.stage_delete_many(songs, {})

    with patch(RECYCLE, _refuse({"b.mp3"})):
        library.flush_pending_trash()

    library.on_not_recycled.assert_called_once_with(("b.mp3",))
    assert not Path(songs[0]).exists()
    assert Path(songs[1]).read_bytes() == b"old"


def test_a_newer_song_with_the_same_name_is_not_mistaken_for_the_deleted_one(tmp_path: Path) -> None:
    song = _song(tmp_path, "a.mp3")
    library = LibraryController(None)
    library.on_not_recycled = MagicMock()
    library.stage_delete_many([str(song)], {})
    song.write_bytes(b"new download")

    with patch(RECYCLE, _refuse({"a.mp3"})):
        library.flush_pending_trash()

    library.on_not_recycled.assert_not_called()
    assert song.read_bytes() == b"new download"


def _about_the_song(warning: MagicMock) -> list[tuple[str, str]]:
    """Title and text of the warnings about a song that was not deleted."""
    return [call.args[1:3] for call in warning.call_args_list if call.args[1] == "Song Not Deleted"]


def test_the_window_shows_the_song_again_and_says_why(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    song = _song(tmp_path, "a.mp3")
    studio.library_folder = str(tmp_path)
    # Known details mean no background reader opens the song while it is deleted.
    cache_mgr.set_metadata(studio._library_row_path("a.mp3"), {"title": "A", "artist": "", "duration": 5.0})
    studio.refresh_library()
    studio.listbox_lib.selection_set(0)
    with patch("app.ui.dialogs.ask_yes_no", return_value=True):
        studio.delete_library_file()
    assert studio.library_files == []

    with patch(RECYCLE, _refuse({"a.mp3"})), patch("app.ui.dialogs.show_warning") as warning:
        studio.hide_undo(flush=True)  # what happens when the time for Undo is over
        deadline = time.monotonic() + 5
        # By title: on a PC without FFmpeg the window adds a warning of its own.
        while not _about_the_song(warning) and time.monotonic() < deadline:
            studio.root.update()
            time.sleep(0.01)

    ((title, message),) = _about_the_song(warning)
    assert title == "Song Not Deleted"
    assert "a.mp3" in message and "back in your Library" in message
    assert studio.library_files == ["a.mp3"]
    assert song.exists()
