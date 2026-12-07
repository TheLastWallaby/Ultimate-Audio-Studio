"""Tests for "Save Song List": a playlist's songs saved as a text file to read or print."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.controllers.playlist_controller import SONG_LISTS_FOLDER, playlist_text, save_playlist_text
from app.core.cache_manager import cache_mgr
from app.core.file_utils import write_text_atomic
from app.models import SongRow

SAVED_ON = date(2026, 12, 6)


def _pump(window: Any, until: Callable[[], bool], timeout: float = 5.0) -> None:
    """Run the window's event loop until ``until()`` is true, so worker results reach the UI thread."""
    deadline = time.monotonic() + timeout
    while not until() and time.monotonic() < deadline:
        window.root.update()
        time.sleep(0.01)


def _playlist_of(window: Any, folder: Path, *songs: tuple[str, str, float]) -> list[str]:
    """Fill the active playlist with stand-in songs (title, artist and length cached, no file reading)."""
    folder.mkdir(parents=True, exist_ok=True)
    window.library_folder = str(folder)
    paths = []
    for title, artist, seconds in songs:
        name = f"{title}.mp3"
        (folder / name).write_bytes(b"ID3" + bytes(64))
        path = window._library_row_path(name)
        cache_mgr.set_metadata(path, {"title": title, "artist": artist, "duration": seconds})
        paths.append(path)
    window.playlist_ctrl.playlists[window.active_playlist_name] = list(paths)
    window.refresh_playlist_listbox()
    return paths


def _warnings_titled(warned: Any, title: str) -> list[str]:
    """Messages of the warnings shown with this title."""
    return [call.args[2] for call in warned.call_args_list if call.args[1] == title]


def _lists_in(folder: Path) -> list[Path]:
    return sorted((folder / SONG_LISTS_FOLDER).glob("*.txt")) if (folder / SONG_LISTS_FOLDER).exists() else []


# --- The text itself ------------------------------------------------------------------------------------


def test_song_list_numbers_the_songs_with_their_lengths_and_the_total() -> None:
    rows = [SongRow("Moon River — Andy Williams", 165.0), SongRow("Fly Me to the Moon", 148.0)]

    text = playlist_text("Sunday Songs", rows, SAVED_ON)

    assert text.splitlines() == [
        "Playlist: Sunday Songs",
        "Saved on 6 December 2026",
        "",
        "1. Moon River — Andy Williams  (02:45)",
        "2. Fly Me to the Moon  (02:28)",
        "",
        "2 songs, 6 minutes in total",
    ]


def test_song_list_keeps_missing_songs_marked_and_leaves_unknown_lengths_out_of_the_total() -> None:
    rows = [
        SongRow("Gone Song", 200.0, missing=True),
        SongRow("Not Read Yet"),
        *[SongRow(f"Song {n}", 1800.0) for n in range(8)],
    ]

    lines = playlist_text("Long", rows, SAVED_ON).splitlines()

    # Ten songs: the numbers are lined up so the titles start in one column.
    assert lines[3] == " 1. Gone Song  (song file not found)"
    assert lines[4] == " 2. Not Read Yet"
    assert lines[12] == "10. Song 7  (30:00)"
    assert lines[-1] == "10 songs, 4 hours in total (not counting 2 whose length is not known)"


def test_song_list_of_one_song_with_no_known_length_says_only_how_many() -> None:
    assert playlist_text("One", [SongRow("Only")], SAVED_ON).splitlines()[-1] == "1 song"


def test_song_list_says_hours_and_minutes_in_words() -> None:
    rows = [SongRow("A", 3600.0), SongRow("B", 61.0)]

    assert playlist_text("Mix", rows, SAVED_ON).splitlines()[-1] == "2 songs, 1 hour 2 minutes in total"


# --- Writing it to disk ---------------------------------------------------------------------------------


def test_song_list_is_saved_for_notepad_and_an_earlier_list_is_kept(tmp_path: Path) -> None:
    first = save_playlist_text(tmp_path, 'Car: "Best"', "Playlist: one\nSaved\n")
    second = save_playlist_text(tmp_path, 'Car: "Best"', "Playlist: two\n")

    # A name with characters Windows does not allow in a file name still gets a file.
    assert first.name == "Car_ _Best_.txt"
    assert second.name == "Car_ _Best_ (2).txt"
    # UTF-8 with a byte-order mark and Windows line endings, so older Notepad shows it right.
    assert first.read_bytes() == b"\xef\xbb\xbfPlaylist: one\r\nSaved\r\n"
    assert first.read_text(encoding="utf-8-sig") == "Playlist: one\nSaved\n"
    assert second.read_text(encoding="utf-8-sig") == "Playlist: two\n"


def test_failed_write_leaves_no_half_written_file(tmp_path: Path) -> None:
    dest = tmp_path / "list.txt"
    dest.write_text("the earlier list", encoding="utf-8")

    with (
        patch("app.core.file_utils.replace_with_retry", side_effect=OSError(28, "No space left on device")),
        pytest.raises(OSError),
    ):
        write_text_atomic(dest, "the new list\n")

    assert dest.read_text(encoding="utf-8") == "the earlier list"
    assert list(tmp_path.iterdir()) == [dest]


# --- The button in the window ---------------------------------------------------------------------------


def test_save_song_list_writes_the_playlist_and_opens_it_when_asked(studio: Any, tmp_path: Path) -> None:
    _playlist_of(studio, tmp_path / "Library", ("Moon River", "Andy Williams", 165.0), ("Blue Moon", "", 150.0))
    name = studio.active_playlist_name

    with (
        patch("app.ui.dialogs.ask_yes_no", return_value=True) as asked,
        patch("app.ui.features.playlists.os.startfile", create=True) as opened,
    ):
        studio.save_playlist_as_text()
        _pump(studio, lambda: opened.called)

    [saved] = _lists_in(tmp_path)
    lines = saved.read_text(encoding="utf-8-sig").splitlines()
    assert lines[0] == f"Playlist: {name}"
    assert lines[3:5] == ["1. Moon River — Andy Williams  (02:45)", "2. Blue Moon  (02:30)"]
    assert "Playlist Song Lists" in asked.call_args.args[2]
    opened.assert_called_once_with(saved)
    assert saved.name in studio.status.cget("text")


def test_save_song_list_of_an_empty_playlist_asks_for_songs_first(studio: Any, tmp_path: Path) -> None:
    studio.playlist_ctrl.playlists[studio.active_playlist_name] = []

    with patch("app.ui.dialogs.show_warning") as warned:
        studio.save_playlist_as_text()

    assert warned.call_args.args[1] == "Empty Playlist"
    assert _lists_in(tmp_path) == []


def test_save_song_list_that_fails_says_so_in_plain_words(studio: Any, tmp_path: Path) -> None:
    _playlist_of(studio, tmp_path / "Library", ("Moon River", "", 165.0))

    with (
        patch("app.ui.features.playlists.save_playlist_text", side_effect=OSError(28, "No space left on device")),
        patch("app.ui.features.playlists.show_friendly_error") as shown,
    ):
        studio.save_playlist_as_text()
        _pump(studio, lambda: shown.called)

    shown.assert_called_once()
    assert isinstance(shown.call_args.args[1], OSError)
    assert "could not be saved" in studio.status.cget("text")


def test_song_list_that_will_not_open_says_where_it_is(studio: Any, tmp_path: Path) -> None:
    _playlist_of(studio, tmp_path / "Library", ("Moon River", "", 165.0))

    with (
        patch("app.ui.dialogs.ask_yes_no", return_value=True),
        patch("app.ui.features.playlists.os.startfile", create=True, side_effect=OSError("no app for .txt")),
        patch("app.ui.dialogs.show_warning") as warned,
    ):
        studio.save_playlist_as_text()
        _pump(studio, lambda: bool(_warnings_titled(warned, "Song List Not Opened")))

    assert len(_lists_in(tmp_path)) == 1
    # By title: on a PC without FFmpeg (the GitHub runner) a "Missing Helper File" warning comes too.
    [message] = _warnings_titled(warned, "Song List Not Opened")
    assert "Playlist Song Lists" in message


def test_song_list_is_not_opened_when_the_user_says_not_now(studio: Any, tmp_path: Path) -> None:
    _playlist_of(studio, tmp_path / "Library", ("Moon River", "", 165.0))

    # conftest answers every question with its cancel value ("Not now").
    with patch("app.ui.features.playlists.os.startfile", create=True) as opened:
        studio.save_playlist_as_text()
        _pump(studio, lambda: bool(_lists_in(tmp_path)) and "Saved the song list" in studio.status.cget("text"))

    assert len(_lists_in(tmp_path)) == 1
    opened.assert_not_called()
