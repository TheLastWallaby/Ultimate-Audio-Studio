"""Evening out the volume uses one gain for the whole song, so soft and loud parts stay as they were."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import ffmpeg_path, is_valid_binary
from app.core.process_utils import run_ffmpeg
from app.main import UltimateAudioStudio
from app.services import exporter
from app.services.exporter import ExportReport
from app.ui.features.export import export_problems, quieter_note

needs_ffmpeg = pytest.mark.skipif(not is_valid_binary(ffmpeg_path), reason="needs a working ffmpeg")


def _stats(loudness: float, peak: float) -> dict[str, str]:
    return {
        "input_i": str(loudness),
        "input_tp": str(peak),
        "input_lra": "8.0",
        "input_thresh": str(loudness - 10),
        "target_offset": "0.0",
    }


def test_a_song_with_room_only_gets_a_gain() -> None:
    assert exporter.loudnorm_filter(_stats(-22.0, -9.0)) == "volume=6.00dB"
    assert exporter.loudnorm_filter(_stats(-8.0, 0.5)) == "volume=-8.00dB"
    assert not exporter.stays_quieter(_stats(-22.0, -9.0))


def test_peaks_are_held_but_only_so_far() -> None:
    held = _stats(-20.0, -2.0)
    assert exporter.loudnorm_filter(held).startswith("volume=4.00dB,alimiter=")
    assert not exporter.stays_quieter(held)

    spiky = _stats(-30.0, -1.5)  # 14 dB are wanted, 6 are possible
    assert exporter.loudnorm_filter(spiky).startswith("volume=6.00dB,alimiter=")
    assert exporter.stays_quieter(spiky)
    assert not exporter.stays_quieter(None)


def _volume(path: Path, start: float) -> float:
    """Mean volume in dB of five seconds from ``start``."""
    result = run_ffmpeg(["-ss", str(start), "-t", "5", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"])
    match = re.search(r"mean_volume: (-?[0-9.]+) dB", result.stderr)
    assert match
    return float(match.group(1))


@needs_ffmpeg
def test_the_difference_between_soft_and_loud_stays(tmp_path: Path) -> None:
    """A soft first half, a louder second half, and peaks that leave no room for the gain."""
    song = tmp_path / "song.wav"
    sound = "aevalsrc='(0.02+0.03*gte(t,20))*sin(2*PI*440*t)+0.7*lt(mod(t,10),0.004)*sin(2*PI*200*t)':d=40:s=44100"
    assert run_ffmpeg(["-y", "-f", "lavfi", "-i", sound, "-ac", "2", str(song)]).returncode == 0
    drive = tmp_path / "drive"
    reports: list[ExportReport] = []

    exporter.usb_export_worker(str(drive), "Trip", [str(song)], normalize=True, on_success=reports.append)

    made = drive / "01 - song.mp3"
    before = _volume(song, 33) - _volume(song, 13)
    assert before > 6
    assert _volume(made, 33) - _volume(made, 13) == pytest.approx(before, abs=0.7)
    peak = run_ffmpeg(["-i", str(made), "-af", "loudnorm=print_format=json", "-f", "null", "-"]).stderr
    assert float(json.loads(peak[peak.rindex("{") : peak.rindex("}") + 1])["input_tp"]) < 0
    assert reports[0].quieter == ("song.wav",)
    assert reports[0].exported == 1


def test_a_quieter_song_is_mentioned_without_calling_it_a_problem(studio: UltimateAudioStudio) -> None:
    report = ExportReport(total=2, exported=2, quieter=("spiky.mp3",))
    assert export_problems(report) == ""
    assert quieter_note(ExportReport(total=2, exported=2)) == ""

    with patch("app.ui.dialogs.show_warning") as warning, patch("app.ui.dialogs.ask_yes_no", return_value=False) as ask:
        studio._usb_export_success(report, "USB E", "E:\\", "Trip")
    warning.assert_not_called()
    assert "spiky.mp3" in ask.call_args.args[2]

    with patch("app.ui.dialogs.show_info") as info:
        studio._cd_export_success(report)
    assert info.call_args.args[1] == "Your CD is ready"
    assert "spiky.mp3" in info.call_args.args[2]


def test_a_song_that_could_not_be_levelled_is_not_called_quieter(tmp_path: Path) -> None:
    song = tmp_path / "song.mp3"
    song.write_bytes(b"ID3" + bytes(64))
    reports: list[ExportReport] = []
    with (
        patch.object(exporter, "measure_loudnorm", return_value=_stats(-30.0, -1.5)),
        patch.object(exporter, "_encode_mp3", return_value=False),
    ):
        exporter.usb_export_worker(
            str(tmp_path / "drive"), "Trip", [str(song)], normalize=True, on_success=reports.append
        )
    assert reports == [ExportReport(total=1, exported=1, not_leveled=("song.mp3",))]
