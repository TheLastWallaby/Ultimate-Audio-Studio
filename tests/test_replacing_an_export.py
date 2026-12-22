"""Replacing the songs on a drive gives the same file names again, and survives a drive pulled out."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from export_fixture import previous_export

from app.services import export_files, exporter
from app.services.exporter import ExportReport

NAMES = ["00_Trip.m3u", "00_Trip.m3u8", "00_UAS_export.json", "01 - One.mp3", "02 - Two.mp3"]


class _PulledOut(BaseException):
    """The drive is gone or the PC lost power: nothing after this point runs, not even cleaning up."""


def _songs(folder: Path, *names: str, content: bytes = b"new") -> list[str]:
    folder.mkdir(exist_ok=True)
    for name in names:
        (folder / name).write_bytes(content + name.encode())
    return [str(folder / name) for name in names]


def _export(drive: Path, songs: list[str], replace: bool = True) -> ExportReport:
    reports: list[ExportReport] = []
    exporter.usb_export_worker(str(drive), "Trip", songs, clear_existing=replace, on_success=reports.append)
    return reports[0]


def _files(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def test_names_stay_the_same_however_often_an_export_is_replaced(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    songs = _songs(tmp_path / "lib", "One.mp3", "Two.mp3")
    for round_number in range(4):
        _songs(tmp_path / "lib", "One.mp3", content=b"round %d" % round_number)
        report = _export(drive, songs)
        assert report == ExportReport(total=2, exported=2)
        assert sorted(path.name for path in drive.iterdir()) == NAMES
        assert (drive / "01 - One.mp3").read_bytes() == b"round %dOne.mp3" % round_number
    assert "01 - One.mp3" in (drive / "00_Trip.m3u8").read_text(encoding="utf-8")


def test_a_name_that_differs_only_in_case_is_replaced_too(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    previous_export(drive, "01 - ONE.mp3", content=b"old")

    _export(drive, _songs(tmp_path / "lib", "One.mp3"))

    assert [path.name for path in drive.glob("*.mp3")] == ["01 - One.mp3"]


def test_a_file_of_someone_else_keeps_its_name_and_ours_stays_the_same(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    (drive / "01 - One.mp3").write_bytes(b"family")
    songs = _songs(tmp_path / "lib", "One.mp3")
    for _round in range(3):
        _export(drive, songs)
        assert (drive / "01 - One.mp3").read_bytes() == b"family"
        assert sorted(path.name for path in drive.glob("*.mp3")) == ["01 - One (2).mp3", "01 - One.mp3"]


def test_an_old_song_open_in_a_player_is_kept_and_reported(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    previous_export(drive, "01 - One.mp3", content=b"old")

    with (drive / "01 - One.mp3").open("rb"):
        report = _export(drive, _songs(tmp_path / "lib", "One.mp3"))

    assert report.exported == 1
    assert report.issues == ("01 - One.mp3 could not be removed. Check the folder before playing it.",)
    assert (drive / "01 - One.mp3").read_bytes() == b"old"
    assert (drive / "01 - One (2).mp3").read_bytes() == b"newOne.mp3"


def _stop_at(step: int, error: type[BaseException]) -> Callable[..., None]:
    """Stands in for ``_move``: raises instead of doing move number ``step``."""
    real = export_files._move
    calls = 0

    def _move(source: Path, target: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == step:
            raise error()
        real(source, target)

    return _move


# Two songs and two playlist files are replaced (8 moves), then an old third song is set aside.
STEPS = range(1, 10)


@pytest.mark.parametrize("same_songs", [True, False])
@pytest.mark.parametrize("step", STEPS)
def test_a_failure_in_the_middle_puts_every_old_file_back(tmp_path: Path, step: int, same_songs: bool) -> None:
    drive = tmp_path / "drive"
    songs = _songs(tmp_path / "lib", "One.mp3", "Two.mp3", "Three.mp3")
    _export(drive, songs)
    before = _files(drive)
    if not same_songs:
        _songs(tmp_path / "lib", "One.mp3", "Two.mp3", content=b"other")
    errors: list[str] = []
    reports: list[ExportReport] = []

    with patch.object(export_files, "_move", _stop_at(step, PermissionError)):
        exporter.usb_export_worker(
            str(drive), "Trip", songs[:2], clear_existing=True, on_error=errors.append, on_success=reports.append
        )

    if step == STEPS[-1]:  # an old song that is in nobody's way: it stays, and that is said
        assert "03 - Three.mp3" in reports[0].issues[0]
        assert (drive / "03 - Three.mp3").exists()
    else:
        assert errors
        assert _files(drive) == before
    assert not list(drive.glob(".uas-*"))


@pytest.mark.parametrize("same_songs", [True, False])
@pytest.mark.parametrize("step", STEPS)
def test_a_drive_pulled_out_in_the_middle_is_put_right_later(tmp_path: Path, step: int, same_songs: bool) -> None:
    drive = tmp_path / "drive"
    songs = _songs(tmp_path / "lib", "One.mp3", "Two.mp3", "Three.mp3")
    _export(drive, songs)
    before = _files(drive)
    if not same_songs:
        _songs(tmp_path / "lib", "One.mp3", "Two.mp3", content=b"other")
    with patch.object(export_files, "_move", _stop_at(step, _PulledOut)), pytest.raises(_PulledOut):
        exporter.usb_export_worker(str(drive), "Trip", songs[:2], clear_existing=True)
    assert len(list(drive.glob(".uas-old-*"))) == 1
    assert len(list(drive.rglob("*.mp3"))) >= 3  # nothing is lost at any moment

    export_files.clean_up_interrupted_exports(drive)

    assert _files(drive) == before
    assert not list(drive.glob(".uas-*"))


def test_a_drive_pulled_out_after_the_new_record_loses_only_the_old_songs(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    songs = _songs(tmp_path / "lib", "One.mp3", "Two.mp3", "Three.mp3")
    _export(drive, songs)
    with patch.object(export_files, "_settle", side_effect=_PulledOut), pytest.raises(_PulledOut):
        exporter.usb_export_worker(str(drive), "Trip", songs[:2], clear_existing=True)

    export_files.clean_up_interrupted_exports(drive)

    assert sorted(path.name for path in drive.iterdir()) == NAMES


def test_a_damaged_journal_never_costs_a_song(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    songs = _songs(tmp_path / "lib", "One.mp3", "Two.mp3")
    _export(drive, songs)
    before = _files(drive)
    hold = drive / ".uas-old-x"
    hold.mkdir()
    (drive / "01 - One.mp3").rename(hold / "01 - One.mp3")
    (hold / "journal.json").write_text("{", encoding="utf-8")

    export_files.clean_up_interrupted_exports(drive)

    assert _files(drive) == before
    assert not hold.exists()


def test_files_of_someone_else_in_the_holding_folder_stay(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    hold = drive / ".uas-old-x"
    hold.mkdir(parents=True)
    (hold / "holiday.jpg").write_bytes(b"photo")

    export_files.clean_up_interrupted_exports(drive)

    assert (hold / "holiday.jpg").read_bytes() == b"photo"


def test_an_old_record_without_an_id_is_still_understood(tmp_path: Path) -> None:
    """Exports made by earlier versions of the app have no id in their record."""
    drive = tmp_path / "drive"
    songs = _songs(tmp_path / "lib", "One.mp3", "Two.mp3")
    _export(drive, songs)
    record = drive / export_files.MANIFEST
    data = json.loads(record.read_text(encoding="utf-8"))
    del data["id"]
    record.write_text(json.dumps(data), encoding="utf-8")

    assert _export(drive, songs) == ExportReport(total=2, exported=2)
    assert sorted(path.name for path in drive.iterdir()) == NAMES
