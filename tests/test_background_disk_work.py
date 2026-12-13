"""Responsiveness and persistence tests for slow drives and rapid playlist edits."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from app.controllers import playlist_controller
from app.controllers.playlist_controller import PlaylistController
from app.core.cache_manager import CacheManager
from app.core.file_utils import atomic_save_json
from app.main import UltimateAudioStudio


def _pump(window: UltimateAudioStudio, done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not done() and time.monotonic() < deadline:
        window.root.update()
        time.sleep(0.01)
    assert done()


def test_rapid_edits_and_close_keep_latest_snapshot(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    """Block a real write and confirm the window processes edits and waits on close."""
    started = threading.Event()
    release = threading.Event()
    writes: list[object] = []
    thread_ids: list[int] = []

    def slow_write(path: Path, data: object) -> None:
        thread_ids.append(threading.get_ident())
        writes.append(data)
        started.set()
        assert release.wait(5)
        atomic_save_json(path, data)

    studio.playlists = {"Trip": []}
    with patch.object(playlist_controller, "atomic_save_json", slow_write):
        try:
            for name in ("a.mp3", "b.mp3", "c.mp3"):
                studio.playlists["Trip"].append(name)
                studio.save_playlists()
            _pump(studio, started.is_set)
            assert thread_ids == [thread_ids[0]] and thread_ids[0] != threading.get_ident()
            studio.playlists["Trip"].append("d.mp3")
            studio.save_playlists()
            studio.request_close()
            assert not studio._is_shutting_down
            tick = threading.Event()
            studio.root.after_idle(tick.set)
            _pump(studio, tick.is_set)
        finally:
            release.set()
        _pump(studio, lambda: studio._is_shutting_down)
    assert writes[0] == {"Trip": ("a.mp3", "b.mp3", "c.mp3")}
    assert len(writes) == 2 and threading.get_ident() not in thread_ids
    assert json.loads((tmp_path / "studio_playlists.json").read_text(encoding="utf-8")) == {
        "Trip": ["a.mp3", "b.mp3", "c.mp3", "d.mp3"]
    }


def test_obsolete_worker_cannot_overwrite_shutdown_save(tmp_path: Path) -> None:
    """A job that started late must not restore removed tracks."""
    path = tmp_path / "lists.json"
    ctrl = PlaylistController(None)
    ctrl.playlists = {"Trip": ["old"]}
    old = ctrl.snapshot()
    ctrl.playlists["Trip"] = ["new"]
    assert ctrl.save(path)
    assert ctrl.save(path, old)
    assert json.loads(path.read_text(encoding="utf-8")) == {"Trip": ["new"]}


def test_failed_save_on_close_keeps_window_open(studio: UltimateAudioStudio) -> None:
    """The user must see the failure before losing the last edit."""
    with patch.object(studio.playlist_ctrl, "save", return_value=False), patch("app.ui.dialogs.show_warning") as warn:
        studio.save_playlists()
        studio.request_close()
        _pump(studio, lambda: warn.called)
    assert studio.root.winfo_exists() and not studio._is_shutting_down


def test_playlist_recovery_keeps_edits_made_during_scan(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    """Relinking works on a private copy and retries against newer edits."""
    folder = tmp_path / "lib"
    folder.mkdir()
    (folder / "match.mp3").write_bytes(b"data")
    studio.library_folder = str(folder)
    studio.playlists = {"Trip": [str(tmp_path / "old" / "match.mp3")]}
    studio.active_playlist_name = "Trip"
    started = threading.Event()
    release = threading.Event()
    relink = PlaylistController.relink_missing
    threads: list[int] = []

    def delayed(controller: PlaylistController, library: str) -> int:
        threads.append(threading.get_ident())
        started.set()
        assert release.wait(5)
        return relink(controller, library)

    with patch.object(PlaylistController, "relink_missing", delayed):
        try:
            studio._relink_playlists()
            _pump(studio, started.is_set)
            studio.playlists["Trip"].append(str(tmp_path / "added.mp3"))
        finally:
            release.set()
        _pump(studio, lambda: studio.playlists["Trip"][0] == str(folder / "match.mp3"))
    assert studio.playlists["Trip"][1] == str(tmp_path / "added.mp3")
    assert threading.get_ident() not in threads


@pytest.mark.parametrize("target", ["USB", "CD"])
def test_slow_export_checks_run_off_ui_and_read_duration_once(
    studio: UltimateAudioStudio, tmp_path: Path, target: str
) -> None:
    """Repeated songs reuse the same measured duration across preflight and export."""
    song = tmp_path / "track.mp3"
    song.write_bytes(b"data")
    studio.playlist_files = [str(song), str(song)]
    studio.export_var.set(target)
    studio._usb_map = {"Test": str(tmp_path)}
    studio._usb_fs_map = {"Test": "FAT32"}
    studio.usb_choice.set("Test")
    controller = studio.export_ctrl
    reads: list[int] = []
    checks: list[int] = []

    def duration(_path: str) -> float:
        reads.append(threading.get_ident())
        return 10.0

    def estimate(*args: object) -> int:
        checks.append(threading.get_ident())
        return 1024

    def folder() -> str:
        checks.append(threading.get_ident())
        return str(tmp_path)

    with (
        patch.object(studio, "_cached_duration", duration),
        patch.object(controller, "estimate_playlist_bytes", estimate),
        patch.object(controller, "get_cd_burn_folder", folder),
        patch.object(controller, "start_" + target.lower() + "_export") as start,
    ):
        studio.export_playlist()
        _pump(studio, lambda: start.called)
        if target == "USB":
            assert start.call_args.kwargs["duration_fn"](str(song)) == 10
        studio._end_export("done")
    assert len(reads) == 1 and len(checks) == 1
    assert threading.get_ident() not in reads + checks


def test_cache_preview_never_stats_a_song_and_expires_on_invalidation(tmp_path: Path) -> None:
    """The list can draw an unverified title without checking an offline drive."""
    song = tmp_path / "song.mp3"
    song.write_bytes(b"data")
    cache = CacheManager(str(tmp_path / "cache"))
    cache.set_metadata(str(song), {"duration": 33})
    with patch.object(Path, "stat", side_effect=AssertionError("disk access")):
        assert cache.preview_metadata(song) == {"duration": 33}
    cache.invalidate(str(song))
    assert cache.preview_metadata(song) is None
    cache.flush()


def test_folder_open_ignores_a_late_listing(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    """Switching folders while a drive wakes up cannot show its old rows."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    started = threading.Event()
    release = threading.Event()
    done = threading.Event()

    def scan(folder: str) -> list[str]:
        assert threading.get_ident() != threading.main_thread().ident
        if folder == str(a):
            started.set()
            assert release.wait(5)
            done.set()
            return ["wrong.mp3"]
        return ["right.mp3"]

    with patch.object(studio.library_ctrl, "scan_files", scan):
        try:
            studio.library_folder = str(a)
            studio._open_library()
            _pump(studio, started.is_set)
            studio.library_folder = str(b)
            studio._open_library()
            _pump(studio, lambda: studio.library_files == ["right.mp3"])
        finally:
            release.set()
        _pump(studio, done.is_set)
        marker = threading.Event()
        studio.root.after(100, marker.set)
        _pump(studio, marker.is_set)
    assert studio.library_files == ["right.mp3"]
