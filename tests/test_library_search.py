"""The Library search box finds songs by file name, title and artist."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path

import pytest

from app.core.cache_manager import cache_mgr
from app.main import UltimateAudioStudio


@pytest.mark.parametrize(
    ("typed", "found"),
    [("QUEEN", ["a.mp3", "c.mp3"]), ("california", ["b.mp3"]), ("b.mp3", ["b.mp3"]), ("abba", [])],
)
def test_search_by_artist_title_or_file_name(
    studio: UltimateAudioStudio, tmp_path: Path, typed: str, found: list[str]
) -> None:
    songs = {
        "a.mp3": ("Bohemian Rhapsody", "Queen"),
        "b.mp3": ("Hotel California", "Eagles"),
        "c.mp3": ("Radio Ga Ga", "Queen"),
    }
    library = tmp_path / "library"
    library.mkdir()
    studio.library_folder = str(library)
    for name, (title, artist) in songs.items():
        (library / name).write_bytes(b"ID3" + bytes(64))
        cache_mgr.set_metadata(studio._library_row_path(name), {"title": title, "artist": artist, "duration": 5.0})
    studio.refresh_library()

    studio.entry_search.delete(0, tk.END)
    studio.entry_search.insert(0, typed)
    studio.apply_library_filter()

    assert studio.visible_files == found
