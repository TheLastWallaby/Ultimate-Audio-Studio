"""Songs marked read-only (every file on a CD is) can be imported and exported like any other."""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from app.controllers.library_controller import ImportResult, LibraryController, remove_stale_work_files
from app.core import file_utils
from app.core.file_utils import copy_file_atomic
from app.services.exporter import ExportReport, usb_export_worker


@pytest.fixture
def cd_song(tmp_path: Path) -> Iterator[Path]:
    song = tmp_path / "cd" / "Track.mp3"
    song.parent.mkdir()
    song.write_bytes(b"ID3" + bytes(5000))
    song.chmod(stat.S_IREAD)
    yield song
    for path in tmp_path.rglob("*"):  # pytest cannot tidy read-only files away on Windows
        path.chmod(stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)


def _read_only(path: Path) -> bool:
    return not path.stat().st_mode & stat.S_IWRITE


def test_a_song_from_a_cd_is_imported_and_can_be_changed(cd_song: Path, tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    done = threading.Event()
    results: list[ImportResult] = []

    def _on_done(result: ImportResult) -> None:
        results.append(result)
        done.set()

    LibraryController(None).import_external_files([(str(cd_song), str(library / "Track.mp3"))], None, _on_done)

    assert done.wait(10)
    assert results == [ImportResult(copied=("Track.mp3",))]
    assert (library / "Track.mp3").read_bytes() == cd_song.read_bytes()
    assert not _read_only(library / "Track.mp3")
    assert _read_only(cd_song)  # the user's own file is left as it was


def test_a_read_only_song_is_exported(cd_song: Path, tmp_path: Path) -> None:
    reports: list[ExportReport] = []

    usb_export_worker(str(tmp_path / "usb"), "Trip", [str(cd_song)], on_success=reports.append)

    assert [(r.exported, r.skipped) for r in reports] == [(1, ())]
    assert (tmp_path / "usb" / "01 - Track.mp3").read_bytes() == cd_song.read_bytes()


def test_a_failed_copy_of_a_read_only_song_leaves_nothing_behind(cd_song: Path, tmp_path: Path) -> None:
    dest = tmp_path / "copy.mp3"

    with patch.object(file_utils, "fsync_file", side_effect=OSError("disk error")), pytest.raises(OSError):
        copy_file_atomic(cd_song, dest)

    assert [p.name for p in tmp_path.iterdir()] == ["cd"]


def test_read_only_leftovers_of_an_earlier_version_are_tidied(tmp_path: Path) -> None:
    leftover = tmp_path / f"Track.mp3.{os.getpid() + 1}.partial"
    leftover.write_bytes(bytes(100))
    leftover.chmod(stat.S_IREAD)

    assert remove_stale_work_files(tmp_path) == 1
    assert list(tmp_path.iterdir()) == []
