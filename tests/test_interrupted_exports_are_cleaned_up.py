"""What an interrupted export left on a drive is removed by the next one, whichever playlist that is."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import pytest
from export_fixture import previous_export

from app.controllers.export_controller import ExportController
from app.core.process_utils import CancelToken, ProcessResult
from app.main import UltimateAudioStudio
from app.services import exporter
from app.services.export_files import clean_up_interrupted_exports, leftover_bytes
from app.services.exporter import ExportReport


def _song(folder: Path, name: str = "song.mp3") -> str:
    folder.mkdir(exist_ok=True)
    (folder / name).write_bytes(b"ID3" + bytes(64))
    return str(folder / name)


def _leftover(playlist_folder: Path) -> Path:
    """The working folder of an export whose drive was pulled out while it wrote the third song."""
    stage = playlist_folder / ".uas-a1b2c3d4"
    stage.mkdir(parents=True)
    (stage / "01 - One.mp3").write_bytes(bytes(1000))
    (stage / "02 - Two.mp3.4711.partial").write_bytes(bytes(500))
    (stage / "03 - Three.mp3.partial").write_bytes(bytes(100))
    return stage


def test_the_next_export_removes_leftovers_of_every_playlist(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    same, other = _leftover(drive / "Trip"), _leftover(drive / "Party")
    (same / "00_Trip.m3u8").write_bytes(b"list")
    (drive / "Party" / "01 - Dance.mp3").write_bytes(b"keep")
    reports: list[ExportReport] = []

    exporter.usb_export_worker(str(drive / "Trip"), "Trip", [_song(tmp_path / "lib")], on_success=reports.append)

    assert reports == [ExportReport(total=1, exported=1)]
    assert not same.exists() and not other.exists()
    assert (drive / "Party" / "01 - Dance.mp3").read_bytes() == b"keep"


def test_files_the_app_did_not_make_are_never_removed(tmp_path: Path) -> None:
    stage = _leftover(tmp_path / "drive" / "Trip")
    (stage / "holiday.jpg").write_bytes(b"photo")
    lookalike = tmp_path / "drive" / "Trip" / "uas-photos"
    lookalike.mkdir()
    (lookalike / "01 - One.mp3").write_bytes(b"mine")
    inside_a_folder = tmp_path / "drive" / "Music" / "Deep" / ".uas-x"
    inside_a_folder.mkdir(parents=True)

    clean_up_interrupted_exports(tmp_path / "drive" / "Trip")

    assert [path.name for path in stage.iterdir()] == ["holiday.jpg"]
    assert (lookalike / "01 - One.mp3").exists()
    assert inside_a_folder.exists()  # only the playlist folders themselves are looked into


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows feature")
def test_a_link_to_another_folder_is_not_followed(tmp_path: Path) -> None:
    music = tmp_path / "music"
    music.mkdir()
    (music / "01 - Mine.mp3").write_bytes(b"mine")
    trip = tmp_path / "drive" / "Trip"
    trip.mkdir(parents=True)
    link = trip / ".uas-link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(music)], check=True, capture_output=True, timeout=10)

    clean_up_interrupted_exports(trip)

    assert (music / "01 - Mine.mp3").read_bytes() == b"mine"
    link.rmdir()


def test_a_leftover_in_use_does_not_stop_the_export(tmp_path: Path) -> None:
    stage = _leftover(tmp_path / "drive" / "Party")
    reports: list[ExportReport] = []

    with (stage / "01 - One.mp3").open("rb"):
        exporter.usb_export_worker(
            str(tmp_path / "drive" / "Trip"), "Trip", [_song(tmp_path / "lib")], on_success=reports.append
        )

    assert reports == [ExportReport(total=1, exported=1)]


def test_the_space_of_leftovers_counts_as_free(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    _leftover(drive / "Party")
    held = drive / "Trip" / ".uas-old-x"  # old songs waiting to be put back: this space is not free
    held.mkdir(parents=True)
    (held / "01 - Old.mp3").write_bytes(bytes(5000))
    assert leftover_bytes(drive / "Trip") == 1600

    usage = namedtuple("usage", "total used free")(10_000, 9_000, 1_000)
    with patch("app.controllers.export_controller.shutil.disk_usage", return_value=usage):
        assert ExportController(None).inspect_usb_target(str(drive), "Trip").free_bytes == 2_600


def test_closing_the_app_during_an_export_leaves_the_drive_clean(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    folder = Path(studio.export_ctrl.usb_playlist_folder(str(drive), "Trip"))
    folder.mkdir(parents=True)
    previous_export(folder, "01 - Old.mp3")
    started = threading.Event()

    def _slow(args: list[str], timeout: int = 60, cancel_event: CancelToken | None = None) -> ProcessResult:
        Path(args[-1]).write_bytes(b"half a song")
        started.set()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not (cancel_event is not None and cancel_event.is_set()):
            time.sleep(0.01)
        return ProcessResult(-1, "", "stopped")

    with patch.object(exporter, "run_ffmpeg", _slow):
        studio.export_ctrl.start_usb_export(
            str(drive),
            "Trip",
            [_song(tmp_path / "lib", "song.m4a")],
            False,
            on_progress=lambda _pct: None,
            on_status=lambda _text: None,
            on_success=lambda _report: None,
            on_error=lambda _err: None,
            is_shutting_down_fn=lambda: studio._is_shutting_down,
            duration_fn=lambda _path: 1.0,
            clear_existing=True,
        )
        assert started.wait(5)
        assert list(folder.glob(".uas-*"))

        studio.on_close()

    assert sorted(path.name for path in folder.iterdir()) == ["00_UAS_export.json", "01 - Old.mp3"]
