"""Exports and CDs prepare several songs at the same time, and still report them in playlist order."""

from __future__ import annotations

import contextlib
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core.process_utils import CancelToken, ProcessResult
from app.services import cd_burner, exporter, parallel
from app.services.exporter import ExportReport


class _Encoder:
    """Stands in for FFmpeg: every run takes a moment and notes how many run at the same time."""

    def __init__(self, seconds: float = 0.1) -> None:
        self.seconds = seconds
        self.running = 0
        self.most = 0
        self.runs = 0
        self.broken = ""  # a song that cannot be converted
        self._lock = threading.Lock()

    def __call__(self, args: list[str], timeout: int = 60, cancel_event: CancelToken | None = None) -> ProcessResult:
        with self._lock:
            self.runs += 1
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            source = Path(args[args.index("-i") + 1])
            # The first songs take longest, so that they finish last.
            deadline = time.monotonic() + self.seconds * (3 if "song0" in source.name else 1)
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return ProcessResult(-1, "", "stopped")
                time.sleep(0.005)
            if self.broken and self.broken in source.name:
                return ProcessResult(1, "", "Invalid data")
            Path(args[-1]).write_bytes(source.name.encode().ljust(12, b"\0"))  # whole CD samples
            return ProcessResult(0, "", "")
        finally:
            with self._lock:
                self.running -= 1


@pytest.fixture(autouse=True)
def _four_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parallel.os, "cpu_count", lambda: 8)


def _songs(folder: Path, count: int, suffix: str = ".m4a") -> list[str]:
    folder.mkdir()
    for index in range(count):
        (folder / f"song{index}{suffix}").write_bytes(b"data")
    return [str(folder / f"song{index}{suffix}") for index in range(count)]


def test_half_the_processor_is_used() -> None:
    for cores, expected in ((None, 1), (1, 1), (2, 1), (4, 2), (8, 4), (32, 4)):
        with patch.object(parallel.os, "cpu_count", return_value=cores):
            assert parallel.encoders_at_once() == expected


def test_songs_are_encoded_together_and_stay_in_order(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    encoder = _Encoder()
    encoder.broken = "song2"
    songs = [*_songs(tmp_path / "lib", 6), str(tmp_path / "gone.mp3")]
    reports: list[ExportReport] = []
    progress: list[float] = []
    status: list[str] = []

    with patch.object(exporter, "run_ffmpeg", encoder):
        exporter.usb_export_worker(
            str(drive),
            "Trip",
            songs,
            on_success=reports.append,
            on_progress=progress.append,
            on_status=status.append,
        )

    assert 2 <= encoder.most <= 4
    assert reports[0].exported == 5
    assert reports[0].skipped == (
        "song2.m4a (could not be converted; the file may be damaged)",
        "gone.mp3 (file not found)",
    )
    for index in (0, 1, 3, 4, 5):
        assert (drive / f"{index + 1:02d} - song{index}.mp3").read_bytes().rstrip(b"\0") == f"song{index}.m4a".encode()
    listed = (drive / "00_Trip.m3u8").read_text(encoding="utf-8").splitlines()[2::2]
    assert listed == [f"{index + 1:02d} - song{index}.mp3" for index in (0, 1, 3, 4, 5)]
    assert progress == sorted(progress)
    assert [text for text in status if text.startswith("Preparing")] == [
        f"Preparing song {index} of 7..." for index in range(1, 8)
    ]


def test_plain_mp3s_are_copied_one_at_a_time(tmp_path: Path) -> None:
    running: list[int] = []
    threads: set[int] = set()
    real = exporter.copy_file_atomic

    def copy(source: Path, dest: Path) -> None:
        threads.add(threading.get_ident())
        running.append(1)
        real(source, dest)

    with patch.object(exporter, "copy_file_atomic", copy):
        exporter.usb_export_worker(str(tmp_path / "drive"), "Trip", _songs(tmp_path / "lib", 4, ".mp3"))

    assert len(running) == 4
    assert len(threads) == 1


@pytest.mark.parametrize("shutdown", [True, False])
def test_stop_ends_every_running_encoder_at_once(tmp_path: Path, shutdown: bool) -> None:
    drive = tmp_path / "drive"
    encoder = _Encoder(seconds=20)
    stop = threading.Event()
    cancelled: list[int] = []
    threading.Timer(0.3, stop.set).start()
    started = time.monotonic()

    with patch.object(exporter, "run_ffmpeg", encoder):
        exporter.usb_export_worker(
            str(drive),
            "Trip",
            _songs(tmp_path / "lib", 8),
            cancel_event=None if shutdown else stop,
            is_shutting_down_fn=stop.is_set if shutdown else None,
            on_cancelled=lambda done, _total: cancelled.append(done),
        )

    assert time.monotonic() - started < 5
    assert encoder.running == 0
    assert encoder.runs <= 4  # the songs that were waiting never started
    assert cancelled == ([] if shutdown else [0])
    assert list(drive.iterdir()) == []  # no private folder left with half a song in it


def test_a_full_drive_stops_the_songs_that_are_still_waiting(tmp_path: Path) -> None:
    reports: list[ExportReport] = []
    with patch.object(exporter, "run_ffmpeg", side_effect=OSError(28, "No space left on device")) as ffmpeg:
        exporter.usb_export_worker(
            str(tmp_path / "drive"), "Trip", _songs(tmp_path / "lib", 60), on_success=reports.append
        )

    assert reports == [ExportReport(total=60, exported=0, stopped="full")]
    assert ffmpeg.call_count < 60


def test_closing_early_waits_for_the_running_jobs() -> None:
    finished: list[int] = []

    def work(item: int, token: CancelToken) -> int:
        while item and not token.is_set():
            time.sleep(0.005)
        finished.append(item)
        return item

    with contextlib.closing(parallel.in_order(work, range(20), 3, lambda: False)) as results:
        assert next(results).result() == 0

    assert len(finished) <= 4


def test_cd_tracks_are_prepared_together_and_burned_in_order(tmp_path: Path) -> None:
    encoder = _Encoder()
    burned: list[str] = []
    writer = MagicMock(FreeSectorsOnMedia=300_000)

    def record(_writer: object, tracks: list[Path], *_args: object) -> str:
        burned.extend(track.read_bytes().rstrip(b"\0").decode() for track in tracks)
        return ""

    with (
        patch.object(exporter, "run_ffmpeg", encoder),
        patch.object(cd_burner, "_blank_writer", return_value=writer),
        patch.object(cd_burner, "_record_disc", record),
    ):
        report = cd_burner.burn_cd(
            _songs(tmp_path / "lib", 6), False, threading.Event(), lambda: True, lambda _: None, lambda _: None
        )

    assert encoder.most >= 2
    assert burned == [f"song{index}.m4a" for index in range(6)]
    assert report.exported == 6


def test_a_cd_song_that_cannot_be_prepared_stops_the_others(tmp_path: Path) -> None:
    encoder = _Encoder()
    encoder.broken = "song1"
    with (
        patch.object(exporter, "run_ffmpeg", encoder),
        patch.object(cd_burner, "_blank_writer"),
        patch.object(cd_burner, "_record_disc") as record,
        pytest.raises(cd_burner.BurnError, match="song1.m4a"),
    ):
        cd_burner.burn_cd(
            _songs(tmp_path / "lib", 30), False, threading.Event(), lambda: True, lambda _: None, lambda _: None
        )
    record.assert_not_called()
    assert encoder.runs < 30
