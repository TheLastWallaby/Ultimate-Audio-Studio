"""Coverage for bounded audio analysis, canvas updates, and window lifetime."""

from __future__ import annotations

import subprocess
import threading
import tkinter as tk
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core import waveform
from app.main import UltimateAudioStudio
from app.models import ReleaseInfo, SearchResult
from app.services import exporter
from app.services.updater import PendingUpdate
from app.ui.search_dialog import SearchChoiceDialog
from app.ui.theme import COLOR_PLAY
from app.ui.update_dialog import UpdateDialog


def _timers(root: tk.Tk) -> set[str]:
    return set(root.tk.splitlist(root.tk.call("after", "info")))


def test_close_stops_decoder_and_untracked_timers(studio: UltimateAudioStudio) -> None:
    """A second Tk window must never inherit a live callback from the first."""
    root = studio.root
    root.after(5000, studio._report_settings_problem)
    root.after_idle(studio._watch_library)
    cancel = studio._active_waveform_cancel
    studio.on_close()
    assert cancel.is_set()
    assert not _timers(root)


@pytest.mark.parametrize("choose", [True, False])
def test_search_timer_lifetime(studio: UltimateAudioStudio, choose: bool) -> None:
    """Search teardown must leave other windows' timers alone."""
    parent = studio.root.after(60000, lambda: None)
    result = SearchResult("x", "Song", "Singer", 5, "0:05", "https://example.invalid/")
    selected: list[SearchResult] = []
    dialog = SearchChoiceDialog(studio.root, "song", [result], selected.append)
    drain = dialog._drain_timer
    assert drain in _timers(studio.root)
    if choose:
        dialog._do_select()
    else:
        dialog._do_cancel()
    assert selected == ([result] if choose else [])
    assert drain not in _timers(studio.root)
    assert parent in _timers(studio.root)


def test_update_wait_is_cancelled_on_close(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    """Closing the dialog cancels its pending restart and queue polling."""
    release = ReleaseInfo("v2", "new", "", "", None, "app.exe", 0, "", "", "")
    pending = PendingUpdate("v2", tmp_path / "app.exe", "abc")
    dialog = UpdateDialog(studio.root, release, pending, busy_reason_fn=lambda: "exporting")
    dialog._restart_now()
    timers = {dialog._restart_timer, dialog._drain_timer}
    assert timers <= _timers(studio.root)
    dialog._on_cancel()
    assert timers.isdisjoint(_timers(studio.root))


@pytest.mark.parametrize("size,bars", [(11, 3), (1600, 220), (100, 31), (3, 19)])
def test_chunked_analysis_preserves_bins_and_loudness(size: int, bars: int) -> None:
    """Use exact full-recording bins, including the last partial block."""
    data = [-600, 150, 0, 300, -100, 2000, -30000, 0, 1, 8, 0, 330, 1] * (1 if bars == 19 else 303)
    chunks = (data[i : i + size] for i in range(0, len(data), size))
    result = waveform._analyze_blocks(chunks, len(data), size, bars, None)
    peaks = [max(map(abs, data[i * len(data) // bars : (i + 1) * len(data) // bars]), default=0) for i in range(bars)]
    assert result.peaks == [peak / max(peaks) for peak in peaks]
    assert result.loudness_db == waveform.measure_loudness_db(data, size)


def test_cancel_and_truncated_data_are_never_cached_as_a_partial_waveform() -> None:
    """Discard incomplete analysis even if some bars have been measured."""
    cancel = threading.Event()
    cancel.set()
    for event in (None, cancel):
        assert waveform._analyze_blocks(iter([[1, 2, 3]]), 6, 3, 2, event) == waveform.AudioAnalysis([], None)


def test_decoder_timeout_reaps_process() -> None:
    """A hung decoder must not block the worker or launch the next fallback."""
    proc = MagicMock()
    proc.poll.return_value = None
    with pytest.raises(subprocess.TimeoutExpired):
        waveform._wait_for_decoder(proc, 0, None, None)
    proc.kill.assert_called_once()
    proc.wait.assert_called_once_with(timeout=5)


def test_missing_mixer_is_never_initialized_from_analysis(tmp_path: Path) -> None:
    """A machine without a sound device can still start the app."""
    path = tmp_path / "broken.mp3"
    path.write_bytes(b"bad")
    with patch("pygame.mixer.get_init", return_value=None), patch("pygame.mixer.init") as initialize:
        assert waveform._mixer_analysis(path, 20, None) is None
    initialize.assert_not_called()


def test_silent_wav_without_ffmpeg_does_not_retry_other_devices(tmp_path: Path) -> None:
    """Silence is a valid decode and needs no second decoder."""
    path = tmp_path / "quiet.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 4000, 0, "NONE", ""))
        stream.writeframes(bytes(8000))
    with (
        patch.object(waveform, "ffmpeg_path", str(tmp_path / "missing.exe")),
        patch.object(waveform, "_mixer_analysis") as mixer,
    ):
        assert waveform.analyze_audio(path) == waveform.AudioAnalysis([], None)
    mixer.assert_not_called()


def test_markers_and_needle_reuse_the_same_bars(studio: UltimateAudioStudio) -> None:
    """Playback and unzoomed marker changes should only update existing items."""
    studio.track_duration = 100.0
    studio.clip_start_sec, studio.clip_end_sec = 0, 100
    studio._current_peaks = [0.25, 0.75, 0.5, 1.0]
    view = studio.waveform_view
    canvas = view.canvas
    with patch.object(studio.scale_progress, "get", return_value=60):
        view.render(True)
        bars = canvas.find_withtag("bars")
        assert len(bars) == 4
        assert canvas.itemcget("bar_1", "fill") == COLOR_PLAY
        studio.clip_start_sec = 50
        view.render()
        assert canvas.find_withtag("bars") == bars
        assert canvas.itemcget("bar_1", "fill") != COLOR_PLAY
        assert canvas.itemcget("bar_2", "fill") == COLOR_PLAY
        with patch.object(canvas, "coords", wraps=canvas.coords) as move:
            view.render()
            move.assert_not_called()
        studio.waveform_zoomed = True
        view.render()
        assert canvas.find_withtag("bars") != bars
        assert canvas.find_withtag("zoom_tag")


def test_long_waveform_ruler_and_loading_state(studio: UltimateAudioStudio) -> None:
    """Ruler density follows the screen and the placeholder follows decoder state."""
    studio.track_duration = 10 * 3600.0
    studio.clip_end_sec = studio.track_duration
    studio._current_peaks = []
    studio.selected_file_path = "recording.wav"
    studio._waveform_loading = True
    view = studio.waveform_view
    view.render()
    assert "Analyzing" in view.canvas.itemcget("loading", "text")
    assert len(view.canvas.find_withtag("ruler")) <= 2 * (max(400, view.canvas.winfo_width()) // 55 + 1)
    studio._waveform_loading = False
    view.render()
    assert "unavailable" in view.canvas.itemcget("loading", "text")


def test_removed_source_during_export_preserves_previous_batch(tmp_path: Path) -> None:
    """An incomplete replacement leaves all existing files untouched."""
    first, second = tmp_path / "a.mp3", tmp_path / "b.mp3"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    folder = tmp_path / "usb"
    exporter.usb_export_worker(str(folder), "Trip", [str(first)])
    before = {p.name: p.read_bytes() for p in folder.iterdir()}

    def remove_second(percent: float) -> None:
        if percent == 50:
            second.unlink()

    results: list[exporter.ExportReport] = []
    exporter.usb_export_worker(
        str(folder),
        "Trip",
        [str(first), str(second)],
        on_progress=remove_second,
        on_success=results.append,
        clear_existing=True,
    )
    assert before and {p.name: p.read_bytes() for p in folder.iterdir()} == before
    assert results[0].exported == 0 and results[0].skipped
