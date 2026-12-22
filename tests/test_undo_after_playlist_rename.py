"""Renaming a playlist keeps its place in the list, and Undo still finds it afterwards."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from app.controllers.playlist_controller import PlaylistController
from app.core.cache_manager import cache_mgr
from app.main import UltimateAudioStudio
from app.ui.dialogs import TextAnswer


def _studio_with_playlists(studio: UltimateAudioStudio, folder: Path) -> list[str]:
    """Three playlists; the middle one is showing and holds the three songs of the Library."""
    folder.mkdir()
    studio.library_folder = str(folder)
    songs = []
    for name in ("a.mp3", "b.mp3", "c.mp3"):
        (folder / name).write_bytes(b"ID3" + bytes(64))
        path = studio._library_row_path(name)
        # Known details mean no background reader opens the song while it is deleted.
        cache_mgr.set_metadata(path, {"title": name, "artist": "", "duration": 5.0})
        songs.append(path)
    studio.playlist_ctrl.playlists = {"First": [], "Trip": list(songs), "Last": []}
    studio.playlist_ctrl.active_playlist_name = "Trip"
    studio.refresh_library()
    studio.refresh_playlist_listbox()
    return songs


def _rename(studio: UltimateAudioStudio, name: str) -> None:
    with patch("app.ui.dialogs.ask_text", return_value=TextAnswer(name)):
        studio.rename_playlist()


def test_a_renamed_playlist_keeps_its_place(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    songs = _studio_with_playlists(studio, tmp_path / "library")

    _rename(studio, "Holiday")

    assert list(studio.playlists) == ["First", "Holiday", "Last"]
    assert studio.playlists["Holiday"] == songs
    assert studio.active_playlist_name == "Holiday"


def test_undo_puts_a_removed_song_back_into_the_renamed_playlist(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    songs = _studio_with_playlists(studio, tmp_path / "library")
    studio.listbox_pl.selection_set(1)
    studio.pl_remove()

    _rename(studio, "Holiday")
    studio._on_undo_click()

    assert studio.playlists["Holiday"] == songs


def test_undo_puts_a_deleted_song_back_into_the_renamed_playlist(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    songs = _studio_with_playlists(studio, tmp_path / "library")
    studio.listbox_lib.selection_set(1)
    with patch("app.ui.dialogs.ask_yes_no", return_value=True):
        studio.delete_library_file()
    assert studio.playlists["Trip"] == [songs[0], songs[2]]

    _rename(studio, "Holiday")
    studio._on_undo_click()

    assert studio.playlists["Holiday"] == songs
    assert Path(songs[1]).is_file()


@pytest.mark.parametrize("taken", ["First", "Trip"])
def test_a_name_that_is_taken_changes_nothing(taken: str) -> None:
    ctrl = PlaylistController(None)
    ctrl.playlists = {"First": ["x.mp3"], "Trip": ["a.mp3", "b.mp3"]}
    ctrl.remove_track_with_undo("Trip", 0)

    assert not ctrl.rename_playlist("Trip", taken)

    assert ctrl.playlists == {"First": ["x.mp3"], "Trip": ["b.mp3"]}
    assert ctrl.undo_remove() == ("Trip", 0, "a.mp3")
