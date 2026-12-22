"""Regression tests: test foundations, safe import, failed conversions, eject binding, truthful export reports."""

from __future__ import annotations

import threading
import time
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from app import platform_utils
from app.config import ERROR_LOG_PATH, MUSIC_DIR, PLAYLISTS_PATH, SETTINGS_PATH
from app.controllers.library_controller import ImportResult, LibraryController
from app.core import audio_engine
from app.core.audio_engine import AudioEngine
from app.core.file_utils import copy_file_atomic
from app.core.task_manager import TaskManager, task_mgr
from app.main import UltimateAudioStudio
from app.models import DriveInfo
from app.services import exporter
from app.services.exporter import ExportReport
from app.ui.features.export import DriveAnnounce, export_problems


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def _pump(window: UltimateAudioStudio, until: Callable[[], bool], timeout: float = 5.0) -> None:
    """Run the window's event loop until ``until()`` is true, so worker results reach the UI thread."""
    deadline = time.monotonic() + timeout
    while not until() and time.monotonic() < deadline:
        window.root.update()
        time.sleep(0.01)


def _make_song(folder: Path, name: str = "song0.mp3", content: bytes = b"ID3" + bytes(64)) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    song = folder / name
    song.write_bytes(content)
    return song


# --- Test foundations ---------------------------------------------------------------------------------


def test_worker_pool_can_be_restarted_after_shutdown() -> None:
    pool = TaskManager(max_workers=2)
    pool.shutdown()
    assert pool.submit_task(lambda: 1) is None  # dropped without an error: the trap the fixture closes

    pool.restart()
    future = pool.submit_task(lambda: 41 + 1)

    assert future is not None
    assert future.result(timeout=5) == 42
    pool.shutdown(wait=True)


def test_closing_a_window_shuts_the_shared_worker_pool_down() -> None:
    root = tk.Tk()
    root.withdraw()
    UltimateAudioStudio(root).on_close()

    assert task_mgr.submit_task(lambda: "ran") is None  # left shut down on purpose for the next test


def test_the_next_test_still_gets_a_running_worker_pool() -> None:
    # Runs straight after the test above, which closed a window: only the autouse fixture in
    # conftest.py can have brought the pool back.
    future = task_mgr.submit_task(lambda: "ran")

    assert future is not None
    assert future.result(timeout=5) == "ran"


def test_error_dialogs_do_not_block_a_test() -> None:
    import app.main as main_module
    from app.ui.features import export as export_feature

    root = tk.Tk()
    root.withdraw()
    # If the fixture ever stops covering these, close the dialog instead of hanging the whole run.
    root.after(3000, lambda: [w.destroy() for w in root.winfo_children() if isinstance(w, tk.Toplevel)])
    try:
        export_feature.show_friendly_error(root, "disk full", "export")
        main_module.show_error(root, "Title", "Message")
        assert not [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
    finally:
        root.destroy()


def test_tests_never_use_the_real_music_folder() -> None:
    real_music = Path.home() / "Music"
    for path in (MUSIC_DIR, PLAYLISTS_PATH, SETTINGS_PATH, ERROR_LOG_PATH):
        assert not Path(path).is_relative_to(real_music), path


INIT_TCL_ERROR = "Can't find a usable init.tcl in the following directories: \n    {C:\\Python\\tcl\\tcl8.6}"


def _tcl_startup_failing(times: int, message: str) -> tuple[Callable[..., object], list[str]]:
    """A stand-in for Tcl's start-up that fails ``times`` times with ``message``, then works."""
    real_create = tk._tkinter.create  # type: ignore[attr-defined]
    calls: list[str] = []

    def _create(*args: object, **kwargs: object) -> object:
        calls.append("create")
        if len(calls) <= times:
            raise tk.TclError(message)
        return real_create(*args, **kwargs)

    return _create, calls


@pytest.mark.parametrize(
    "error",
    [
        INIT_TCL_ERROR,
        "Can't find a usable tk.tcl in the following directories: C:/tcl/tk8.6",
        'couldn\'t read file "C:/tcl/tk8.6/ttk/spinbox.tcl": no such file or directory',
        'invalid command name "tcl_findLibrary"',
    ],
)
def test_window_startup_is_retried_when_tcl_cannot_read_its_library(error: str) -> None:
    create, calls = _tcl_startup_failing(1, error)

    with patch.object(tk._tkinter, "create", side_effect=create), patch("time.sleep"):  # type: ignore[attr-defined]
        root = tk.Tk()
    root.destroy()

    assert len(calls) == 2


def test_window_startup_gives_up_when_tcl_keeps_failing() -> None:
    create, calls = _tcl_startup_failing(99, INIT_TCL_ERROR)

    with patch.object(tk._tkinter, "create", side_effect=create), patch("time.sleep"):  # type: ignore[attr-defined]
        try:
            tk.Tk()
        except tk.TclError as err:
            assert "init.tcl" in str(err)
        else:
            raise AssertionError("a window was created although Tcl never started")

    assert len(calls) == 3  # TK_STARTUP_ATTEMPTS in conftest.py


def test_other_window_startup_errors_are_not_retried() -> None:
    create, calls = _tcl_startup_failing(1, "couldn't connect to display")

    with patch.object(tk._tkinter, "create", side_effect=create), patch("time.sleep"):  # type: ignore[attr-defined]
        try:
            tk.Tk()
        except tk.TclError as err:
            assert "display" in str(err)
        else:
            raise AssertionError("an unrelated start-up error was swallowed")

    assert len(calls) == 1


# --- Import -------------------------------------------------------------------------------------------


def _run_import(planned: list[tuple[str, str]]) -> ImportResult:
    """Run the import on its worker and wait for the result."""
    results: list[ImportResult] = []
    done = threading.Event()

    def _on_done(result: ImportResult) -> None:
        results.append(result)
        done.set()

    LibraryController(None).import_external_files(planned, is_shutting_down_fn=None, on_done=_on_done)
    assert done.wait(timeout=10), "the import never reported back"
    return results[0]


def test_two_songs_with_the_same_name_are_both_imported(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    first = _make_song(tmp_path / "album a", "Song.mp3", b"first")
    second = _make_song(tmp_path / "album b", "Song.mp3", b"second")

    planned, already_there = LibraryController.build_import_plan([str(first), str(second)], str(library))
    result = _run_import(planned)

    assert already_there == []
    assert result == ImportResult(copied=("Song.mp3", "Song (2).mp3"), renamed=("Song (2).mp3",))
    assert (library / "Song.mp3").read_bytes() == b"first"
    assert (library / "Song (2).mp3").read_bytes() == b"second"


def test_new_name_skips_names_the_library_already_uses(tmp_path: Path) -> None:
    library = tmp_path / "library"
    _make_song(library, "Song (2).mp3", b"mine")
    first = _make_song(tmp_path / "a", "Song.mp3")
    second = _make_song(tmp_path / "b", "song.MP3")  # Windows treats this as the same name

    planned, _ = LibraryController.build_import_plan([str(first), str(second)], str(library))

    assert [Path(dest).name for _, dest in planned] == ["Song.mp3", "song (3).MP3"]


def test_a_file_dropped_twice_is_imported_once(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    song = _make_song(tmp_path / "album", "Song.mp3")

    planned, _ = LibraryController.build_import_plan([str(song.parent), str(song)], str(library))

    assert [Path(dest).name for _, dest in planned] == ["Song.mp3"]


def test_failed_copy_is_reported_and_leaves_nothing_behind(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    good = _make_song(tmp_path / "usb", "Good.mp3", b"good")
    bad = _make_song(tmp_path / "usb", "Bad.mp3", b"bad song")
    real_copy = __import__("shutil").copy2

    def _drive_removed_mid_copy(src: str | Path, dst: str | Path, **kwargs: object) -> object:
        if Path(src).name == "Bad.mp3":
            Path(dst).write_bytes(b"ba")
            raise OSError("The device is not ready")
        return real_copy(src, dst, **kwargs)

    planned, _ = LibraryController.build_import_plan([str(bad), str(good)], str(library))
    with patch("shutil.copy2", side_effect=_drive_removed_mid_copy):
        result = _run_import(planned)

    assert result == ImportResult(copied=("Good.mp3",), failed=("Bad.mp3",))
    assert _names(library) == ["Good.mp3"]


def test_replacing_a_library_song_keeps_it_when_the_copy_fails(tmp_path: Path) -> None:
    library = tmp_path / "library"
    mine = _make_song(library, "Song.mp3", b"my copy")
    incoming = _make_song(tmp_path / "usb", "Song.mp3", b"the new copy")

    def _cut_off(_src: str | Path, dst: str | Path, **_kwargs: object) -> None:
        Path(dst).write_bytes(b"the n")
        raise OSError("The device is not ready")

    with patch("shutil.copy2", side_effect=_cut_off):
        result = _run_import([(str(incoming), str(mine))])

    assert result == ImportResult(failed=("Song.mp3",))
    assert mine.read_bytes() == b"my copy"
    assert _names(library) == ["Song.mp3"]


def test_short_copy_is_rejected(tmp_path: Path) -> None:
    src = _make_song(tmp_path, "Song.mp3", b"complete")
    dest = tmp_path / "copy.mp3"

    def _short(_src: str | Path, dst: str | Path, **_kwargs: object) -> None:
        Path(dst).write_bytes(b"comp")

    with patch("shutil.copy2", side_effect=_short):
        try:
            copy_file_atomic(src, dest)
        except OSError as err:
            assert "incomplete" in str(err)
        else:
            raise AssertionError("a short copy was accepted")
    assert _names(tmp_path) == ["Song.mp3"]


def test_import_tells_the_user_what_was_renamed_and_what_failed(studio: UltimateAudioStudio) -> None:
    result = ImportResult(copied=("A.mp3", "Song (2).mp3"), renamed=("Song (2).mp3",), failed=("Bad.mp3",))
    with patch("app.ui.dialogs.show_warning") as warn:
        studio._on_copy_external_done(result)

    assert "Added 2 song(s)" in studio.status.cget("text")
    assert "Song (2).mp3" in studio.status.cget("text")
    assert warn.call_args[0][1] == "Some Songs Could Not Be Added"
    assert "Bad.mp3" in warn.call_args[0][2]
    assert not studio._importing


# --- Songs that must be converted before they can be played ------------------------------------------


def test_prepare_for_playback_reports_whether_the_conversion_worked(tmp_path: Path) -> None:
    song = _make_song(tmp_path, "song.m4a", b"not really audio")
    engine = AudioEngine()

    with (
        patch("app.core.audio_engine.PREVIEW_CACHE_DIR", str(tmp_path / "cache")),
        patch("app.core.audio_engine.run_ffmpeg", return_value=SimpleNamespace(returncode=1, stderr="")),
    ):
        assert engine.prepare_for_playback(str(song)) is False

    def _converts(args: list[str], **_kwargs: object) -> SimpleNamespace:
        Path(args[-1]).write_bytes(b"RIFF")
        return SimpleNamespace(returncode=0, stderr="")

    with (
        patch("app.core.audio_engine.PREVIEW_CACHE_DIR", str(tmp_path / "cache")),
        patch("app.core.audio_engine.run_ffmpeg", side_effect=_converts),
    ):
        assert engine.prepare_for_playback(str(song)) is True


def test_failed_conversion_is_reported_and_playback_is_not_started(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    song = _make_song(tmp_path, "song.m4a", b"not really audio")
    start = MagicMock()

    with (
        patch.object(studio.audio_engine, "prepare_for_playback", return_value=False),
        patch("app.ui.features.player.show_friendly_error") as shown,
    ):
        studio._when_playable(str(song), start)
        _pump(studio, lambda: shown.called or start.called)

    # Starting playback would run the failed conversion again, on the window's own thread.
    start.assert_not_called()
    shown.assert_called_once()
    assert "song.m4a" in shown.call_args[0][1]
    assert shown.call_args[0][2] == "playback"
    assert not studio._busy


def test_converted_song_starts_playing(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    song = _make_song(tmp_path, "song.m4a", b"not really audio")
    start = MagicMock()

    with (
        patch.object(studio.audio_engine, "prepare_for_playback", return_value=True),
        patch("app.ui.features.player.show_friendly_error") as shown,
    ):
        studio._when_playable(str(song), start)
        _pump(studio, lambda: start.called)

    start.assert_called_once()
    shown.assert_not_called()


def test_clip_preview_reports_a_failed_conversion(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    song = _make_song(tmp_path, "song.m4a", b"not really audio")
    studio.selected_file_path = str(song)
    studio.clip_start_sec = 0.0
    studio.clip_end_sec = 5.0

    with (
        patch.object(studio.audio_engine, "prepare_for_playback", return_value=False),
        patch.object(studio.playback_ctrl, "prepare_audition", return_value=None),
        patch.object(studio, "_start_test_clip") as start,
        patch("app.ui.features.clip_editor.show_friendly_error") as shown,
    ):
        studio.test_clip()
        _pump(studio, lambda: shown.called or start.called)

    start.assert_not_called()
    shown.assert_called_once()
    assert not studio._busy


# --- USB drive selection and eject --------------------------------------------------------------------


def _refresh_drives(
    studio: UltimateAudioStudio, drives: list[tuple[str, str, str]], announce: DriveAnnounce = "always"
) -> None:
    """Read the drives (on a worker, as the app does) and wait until the window has shown them."""
    with (
        patch("app.ui.features.export.list_removable_drives", return_value=drives),
        patch.object(studio, "_show_usb_drives", wraps=studio._show_usb_drives) as shown,
    ):
        studio.refresh_usb_drives(announce)
        _pump(studio, lambda: shown.called)
    assert studio._usb_map == {label: root for root, label, _fs in drives}


def test_refreshing_the_drive_list_keeps_the_chosen_drive(studio: UltimateAudioStudio) -> None:
    two = [("E:\\", "USB E", "FAT32"), ("F:\\", "USB F", "FAT32")]
    three = [("D:\\", "USB D", "FAT32"), *two]

    _refresh_drives(studio, two)
    studio.usb_choice.set("USB F")
    _refresh_drives(studio, three)  # a third drive is plugged in
    assert studio.usb_choice.get() == "USB F"

    _refresh_drives(studio, three[:2])  # the chosen drive is unplugged
    assert studio.usb_choice.get() == "USB D"


def test_finished_export_ejects_the_drive_it_was_written_to(studio: UltimateAudioStudio) -> None:
    studio._usb_map = {"USB E": "E:\\", "USB F": "F:\\"}
    studio.usb_choice.set("USB F")  # another drive was selected while the export ran

    with (
        patch("app.ui.dialogs.ask_choice", return_value="yes"),
        patch("app.ui.features.export.list_removable_drives", return_value=[]),
        patch.object(studio.export_ctrl, "eject_usb_drive", return_value=(True, "")) as eject,
    ):
        studio._usb_export_success(ExportReport(total=1, exported=1), "USB E", "E:\\")
        _pump(studio, lambda: eject.called and not studio._ejecting)

    eject.assert_called_once_with("E:\\")


def test_drive_cannot_be_ejected_while_songs_are_copied_to_it(studio: UltimateAudioStudio) -> None:
    drives = [("E:\\", "USB E", "FAT32")]
    studio._usb_map = {"USB E": "E:\\"}
    studio.usb_choice.set("USB E")
    studio._export_drive_root = "E:\\"

    with (
        patch("app.ui.dialogs.show_info") as info,
        patch("app.ui.features.export.list_removable_drives", return_value=drives),
        patch.object(studio.export_ctrl, "eject_usb_drive", return_value=(True, "")) as eject,
    ):
        studio.eject_selected_usb()
        eject.assert_not_called()
        assert info.call_args[0][1] == "Export Still Running"

        studio._end_export("done")
        studio.eject_selected_usb()
        _pump(studio, lambda: eject.called and not studio._ejecting)
        eject.assert_called_once_with("E:\\")


# --- Export reports -----------------------------------------------------------------------------------


def test_usb_export_says_when_a_song_could_not_be_levelled(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    song = _make_song(tmp_path / "library")
    done: list[ExportReport] = []

    with (
        patch("app.services.exporter.measure_loudnorm", return_value=None),
        patch("app.services.exporter._encode_mp3", return_value=False),  # FFmpeg could not level it
    ):
        exporter.usb_export_worker(str(drive), "Trip", [str(song)], normalize=True, on_success=done.append)

    assert done == [ExportReport(total=1, exported=1, not_leveled=("song0.mp3",))]
    assert (drive / "01 - song0.mp3").read_bytes() == song.read_bytes()  # still delivered, unchanged


def test_usb_export_without_levelling_has_nothing_to_confess(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    done: list[ExportReport] = []

    exporter.usb_export_worker(str(drive), "Trip", [str(_make_song(tmp_path / "library"))], on_success=done.append)

    assert done == [ExportReport(total=1, exported=1)]


def test_missing_song_is_reported_as_skipped_not_exported(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    done: list[ExportReport] = []

    exporter.usb_export_worker(str(drive), "Trip", [str(tmp_path / "gone.mp3")], on_success=done.append)

    assert done == [ExportReport(total=1, exported=0, skipped=("gone.mp3 (file not found)",))]


def test_cd_export_says_when_a_track_could_not_be_levelled(tmp_path: Path) -> None:
    cd = tmp_path / "cd"
    cd.mkdir()
    song = _make_song(tmp_path / "library")
    done: list[ExportReport] = []

    with (
        patch("app.services.exporter.measure_loudnorm", return_value=None),
        patch("app.services.exporter.run_ffmpeg", side_effect=_ffmpeg_failing_to_level),
    ):
        exporter.cd_export_worker(str(cd), [str(song)], normalize=True, on_success=done.append)

    assert done == [ExportReport(total=1, exported=1, not_leveled=("song0.mp3",))]
    assert sorted(p.name for p in cd.iterdir()) == ["00_UAS_export.json", "01 - song0.wav"]


def test_export_summary_separates_skipped_songs_from_unlevelled_ones() -> None:
    assert export_problems(ExportReport(total=3, exported=3)) == ""

    text = export_problems(
        ExportReport(total=3, exported=2, skipped=("gone.mp3 (file not found)",), not_leveled=("quiet.mp3",))
    )

    assert "1 song(s) could not be processed:\n• gone.mp3 (file not found)" in text
    assert "1 song(s) were exported at their original volume" in text
    assert "• quiet.mp3" in text


def test_finished_usb_export_shows_the_songs_left_at_their_original_volume(studio: UltimateAudioStudio) -> None:
    with patch("app.ui.dialogs.show_warning") as warn:  # the eject question is cancelled by the fixture
        studio._usb_export_success(ExportReport(total=2, exported=2, not_leveled=("quiet.mp3",)), "USB E", "E:\\")

    assert warn.call_args[0][1] == "Export Finished with Some Problems"
    assert "Exported 2 of 2 song(s)" in warn.call_args[0][2]
    assert "quiet.mp3" in warn.call_args[0][2]


# --- A USB drive that fills up or is pulled out during an export ------------------------------------


def _three_songs(tmp_path: Path) -> list[str]:
    return [str(_make_song(tmp_path / "library", f"song{i}.mp3")) for i in range(3)]


def _copy_failing_on_second(fail: Callable[[Path], OSError]) -> tuple[Callable[..., None], list[str]]:
    """copy_file_atomic that copies the first song, then fails with ``fail(dest)``; records each attempt."""
    attempts: list[str] = []

    def _copy(src: str | Path, dest: str | Path) -> None:
        attempts.append(Path(dest).name)
        if len(attempts) == 2:
            raise fail(Path(dest))
        copy_file_atomic(src, dest)

    return _copy, attempts


def test_full_usb_drive_stops_the_export_at_the_first_song_that_does_not_fit(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    copy, attempts = _copy_failing_on_second(lambda _dest: OSError(28, "No space left on device"))
    done: list[ExportReport] = []

    with patch("app.services.exporter.copy_file_atomic", side_effect=copy):
        exporter.usb_export_worker(str(drive), "Trip", _three_songs(tmp_path), on_success=done.append)

    assert done == [ExportReport(total=3, exported=1, stopped="full")]
    assert len(attempts) == 2  # the third song was not tried
    assert "01 - song0.mp3" in [p.name for p in drive.iterdir()]


def test_unplugged_usb_drive_stops_the_export(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()

    def _unplugged(_dest: Path) -> OSError:
        for entry in drive.iterdir():
            for staged in entry.iterdir():
                staged.unlink()
            entry.rmdir()
        drive.rmdir()
        return OSError(21, "The device is not ready")

    copy, attempts = _copy_failing_on_second(_unplugged)
    done: list[ExportReport] = []

    with patch("app.services.exporter.copy_file_atomic", side_effect=copy):
        exporter.usb_export_worker(str(drive), "Trip", _three_songs(tmp_path), on_success=done.append)

    assert done == [ExportReport(total=3, exported=0, stopped="removed")]
    assert len(attempts) == 2


def test_full_drive_is_not_tried_again_after_ffmpeg_fails(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    done: list[ExportReport] = []
    ffmpeg = MagicMock(return_value=SimpleNamespace(returncode=1, stdout="", stderr=""))

    def _free_space(_folder: object) -> SimpleNamespace:
        # Room on the drive until FFmpeg has filled it while encoding the first song.
        return SimpleNamespace(total=1, used=1, free=0 if ffmpeg.called else 10**9)

    with (
        patch("app.services.exporter.measure_loudnorm", return_value=None),
        patch("app.services.exporter.run_ffmpeg", ffmpeg),
        patch("app.services.exporter.shutil.disk_usage", side_effect=_free_space),
        patch("app.services.exporter.copy_file_atomic") as copy,
        patch("app.services.exporter.encoders_at_once", return_value=1),  # so that the attempts can be counted
    ):
        exporter.usb_export_worker(str(drive), "Trip", _three_songs(tmp_path), normalize=True, on_success=done.append)

    assert done == [ExportReport(total=3, exported=0, stopped="full")]
    copy.assert_not_called()  # no fallback copy onto a full drive
    assert ffmpeg.call_count == 2  # the first song's two encoding attempts; the others were not tried


def test_song_that_fails_is_skipped_with_a_plain_reason(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    copy, _attempts = _copy_failing_on_second(lambda _dest: PermissionError(13, "Permission denied"))
    done: list[ExportReport] = []

    with patch("app.services.exporter.copy_file_atomic", side_effect=copy):
        exporter.usb_export_worker(str(drive), "Trip", _three_songs(tmp_path), on_success=done.append)

    assert done == [ExportReport(total=3, exported=2, skipped=("song1.mp3 (file is in use)",))]


def test_encoded_track_appears_only_when_complete(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    written: list[str] = []

    def _ffmpeg(args: list[str], **_kwargs: object) -> SimpleNamespace:
        written.append(Path(args[-1]).name)
        Path(args[-1]).write_bytes(b"encoded")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with (
        patch("app.services.exporter.measure_loudnorm", return_value=None),
        patch("app.services.exporter.run_ffmpeg", side_effect=_ffmpeg),
    ):
        exporter.usb_export_worker(str(drive), "Trip", [_three_songs(tmp_path)[0]], normalize=True)

    assert written == ["01 - song0.mp3.partial"]
    assert (drive / "01 - song0.mp3").read_bytes() == b"encoded"
    assert not any(p.name.endswith(".partial") for p in drive.iterdir())


def test_unverified_partial_files_are_never_owned(tmp_path: Path) -> None:
    (tmp_path / "01 - Song.mp3.partial").write_bytes(b"cut off")
    (tmp_path / "notes.partial").write_bytes(b"not ours")

    assert exporter.find_previous_export(str(tmp_path)) == []


def test_full_cd_folder_stops_the_cd_export(tmp_path: Path) -> None:
    cd = tmp_path / "cd"
    cd.mkdir()
    done: list[ExportReport] = []

    with (
        patch("app.services.exporter.encoders_at_once", return_value=1),  # so that the attempts can be counted
        patch("app.services.exporter.run_ffmpeg", side_effect=OSError(28, "No space left on device")) as ffmpeg,
    ):
        exporter.cd_export_worker(str(cd), _three_songs(tmp_path), on_success=done.append)

    assert done == [ExportReport(total=3, exported=0, stopped="full")]
    assert ffmpeg.call_count == 1


def test_stopped_export_is_explained_in_plain_words() -> None:
    full = export_problems(ExportReport(total=5, exported=2, stopped="full"))
    removed = export_problems(ExportReport(total=5, exported=2, stopped="removed"))

    assert full.startswith("The USB drive is full, so the export stopped after 2 of 5 song(s).")
    assert removed.startswith("The USB drive was unplugged or stopped working")
    assert "Errno" not in full + removed


def test_unplugged_drive_is_not_offered_for_eject(studio: UltimateAudioStudio) -> None:
    with patch("app.ui.dialogs.show_warning") as warn, patch("app.ui.dialogs.ask_yes_no") as ask:
        studio._usb_export_success(ExportReport(total=3, exported=0, stopped="removed"), "USB E", "E:\\")

    assert warn.call_args[0][1] == "Export Stopped"
    ask.assert_not_called()
    assert "unplugged" in studio.status.cget("text")


# --- Converting a song for playback ------------------------------------------------------------------


def _fake_conversion(written: bytes = b"RIFF complete", returncode: int = 0, delay: float = 0.0) -> MagicMock:
    """Stands in for run_ffmpeg: writes ``written`` to the output file (the last argument)."""

    def _run(args: list[str], **_kwargs: object) -> SimpleNamespace:
        out = Path(args[-1])
        out.write_bytes(written[:4])
        time.sleep(delay)  # another conversion may look at the file meanwhile
        out.write_bytes(written)
        return SimpleNamespace(returncode=returncode, stderr="")

    return MagicMock(side_effect=_run)


def test_conversion_that_times_out_is_never_played_half_written(tmp_path: Path) -> None:
    song = _make_song(tmp_path, "song.m4a", b"not really audio")
    cache = tmp_path / "cache"
    engine = AudioEngine()
    timed_out = _fake_conversion(written=b"RIFF half", returncode=-1)

    with (
        patch("app.core.audio_engine.PREVIEW_CACHE_DIR", str(cache)),
        patch("app.core.audio_engine.run_ffmpeg", timed_out),
    ):
        assert engine.prepare_for_playback(str(song)) is False
        assert list(cache.iterdir()) == []  # nothing left that a later call could take for a finished WAV
        assert engine.prepare_for_playback(str(song)) is False

    assert timed_out.call_count == 2  # the second call converted again instead of trusting a leftover


def test_two_conversions_of_one_song_run_one_after_the_other(tmp_path: Path) -> None:
    song = _make_song(tmp_path, "song.wma", b"not really audio")
    engine = AudioEngine()
    slow = _fake_conversion(delay=0.3)
    results: list[str] = []

    with (
        patch("app.core.audio_engine.PREVIEW_CACHE_DIR", str(tmp_path / "cache")),
        patch("app.core.audio_engine.run_ffmpeg", slow),
    ):
        threads = [
            threading.Thread(target=lambda: results.append(engine.get_playable_audio_path(str(song)))) for _ in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

    assert slow.call_count == 1
    assert len(set(results)) == 1 and results[0].endswith(".wav")
    assert Path(results[0]).read_bytes() == b"RIFF complete"


def test_replaced_song_is_converted_again(tmp_path: Path) -> None:
    song = _make_song(tmp_path, "song.m4a", b"the old song")
    engine = AudioEngine()

    with patch("app.core.audio_engine.PREVIEW_CACHE_DIR", str(tmp_path / "cache")):
        with patch("app.core.audio_engine.run_ffmpeg", _fake_conversion(b"RIFF old")):
            old_wav = engine.get_playable_audio_path(str(song))
        song.write_bytes(b"a different, longer song")
        assert engine.needs_conversion(str(song))
        with patch("app.core.audio_engine.run_ffmpeg", _fake_conversion(b"RIFF new")):
            new_wav = engine.get_playable_audio_path(str(song))

    assert new_wav != old_wav
    assert Path(new_wav).read_bytes() == b"RIFF new"
    assert not Path(old_wav).exists()  # the old song's WAV is cleaned up


def test_conversion_timeout_grows_with_the_song() -> None:
    def _timeout(seconds: float) -> int:
        with patch("app.core.audio_engine.read_track_metadata", return_value=SimpleNamespace(duration=seconds)):
            return audio_engine._conversion_timeout_sec("song.m4a")

    assert _timeout(0) == 600  # length unknown
    assert _timeout(30) == 75
    assert _timeout(2 * 3600) == 1800


# --- Listing USB drives -------------------------------------------------------------------------------


def test_empty_card_reader_slot_is_not_listed() -> None:
    kernel32 = MagicMock()
    kernel32.GetLogicalDrives.return_value = (1 << 4) | (1 << 5)  # E: and F:
    kernel32.GetDriveTypeW.return_value = 2  # both removable

    def _volume(root: str, label_buf: Any, _n: int, _a: None, _b: None, _c: None, fs_buf: Any, _m: int) -> int:
        if root != "F:\\":
            return 0  # E: is a card-reader slot with no card in it
        label_buf.value = "MUSIC"
        fs_buf.value = "exFAT"
        return 1

    kernel32.GetVolumeInformationW.side_effect = _volume
    with patch("app.platform_utils.ctypes.windll", SimpleNamespace(kernel32=kernel32)):
        drives = platform_utils.list_removable_drives()

    assert [(d.root, d.display_label, d.fs_type) for d in drives] == [
        ("F:\\", "USB Drive: MUSIC (F:\\) [exFAT]", "exFAT")
    ]
    # Windows' "There is no disk in the drive" box is held back while checking, then allowed again.
    assert kernel32.SetThreadErrorMode.call_count == 2


# --- USB drive work stays off the window's thread -----------------------------------------------------


def test_drives_are_read_on_a_worker(studio: UltimateAudioStudio) -> None:
    threads: list[threading.Thread] = []

    def _list() -> list[tuple[str, str, str]]:
        threads.append(threading.current_thread())
        return [("E:\\", "USB E", "FAT32")]

    with patch("app.ui.features.export.list_removable_drives", side_effect=_list):
        studio.refresh_usb_drives()
        _pump(studio, lambda: "USB E" in studio._usb_map)

    assert threads and threads[0] is not threading.main_thread()


def test_eject_keeps_the_window_responsive(studio: UltimateAudioStudio) -> None:
    studio._usb_map = {"USB E": "E:\\"}
    studio.usb_choice.set("USB E")
    windows_lets_go = threading.Event()

    def _slow_eject(_root: str) -> tuple[bool, str]:
        windows_lets_go.wait(timeout=5)
        return True, ""

    with (
        patch.object(studio.export_ctrl, "eject_usb_drive", side_effect=_slow_eject),
        patch("app.ui.features.export.list_removable_drives", return_value=[]),
        patch("app.ui.dialogs.show_info") as info,
    ):
        studio.eject_selected_usb()  # returns at once; Windows is still working on it

        assert studio._ejecting
        assert "Ejecting" in studio.status.cget("text")
        assert str(studio.btn_usb_eject.cget("state")) == tk.DISABLED
        studio.eject_selected_usb()  # a second click while ejecting does nothing

        windows_lets_go.set()
        _pump(studio, lambda: info.called)

    assert not studio._ejecting
    assert info.call_args[0][1] == "Safe to Remove Hardware"
    assert "safely ejected" in studio.status.cget("text")


def test_export_waits_while_its_drive_is_being_ejected(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    studio._usb_map = {"USB E": str(tmp_path)}
    studio.usb_choice.set("USB E")
    studio._ejecting = True

    with (
        patch("app.ui.dialogs.show_info") as info,
        patch.object(studio.export_ctrl, "start_usb_export") as start,
    ):
        studio._export_to_usb([str(_make_song(tmp_path / "library"))], False)

    start.assert_not_called()
    assert info.call_args[0][1] == "Drive Is Being Ejected"


def test_unrelated_device_change_leaves_the_status_bar_alone(studio: UltimateAudioStudio) -> None:
    drives = [("E:\\", "USB E", "FAT32")]
    _refresh_drives(studio, drives, announce="quiet")
    studio.set_status("Playing: My Song")

    _refresh_drives(studio, drives, announce="changes")  # headphones plugged in: the drives are the same

    assert studio.status.cget("text") == "Playing: My Song"


def test_device_change_reports_a_drive_that_came_or_went(studio: UltimateAudioStudio) -> None:
    _refresh_drives(studio, [], announce="quiet")

    _refresh_drives(studio, [("E:\\", "USB E", "FAT32")], announce="changes")
    assert studio.status.cget("text") == "USB Flash Drive detected: USB E"

    _refresh_drives(studio, [], announce="changes")
    assert studio.status.cget("text") == "USB Flash Drive unplugged."


def test_device_change_never_covers_up_a_running_job(studio: UltimateAudioStudio) -> None:
    _refresh_drives(studio, [], announce="quiet")
    studio.set_busy(True, "Exporting song 3 of 12...")

    _refresh_drives(studio, [("E:\\", "USB E", "FAT32")], announce="changes")

    assert studio.status.cget("text") == "Exporting song 3 of 12..."
    studio.set_busy(False)


def test_refresh_button_always_reports_what_it_found(studio: UltimateAudioStudio) -> None:
    drives = [("E:\\", "USB E", "FAT32")]
    _refresh_drives(studio, drives, announce="quiet")

    _refresh_drives(studio, drives)  # the 🔄 button

    assert studio.status.cget("text") == "Found 1 USB flash drive(s)."


def test_older_drive_scan_is_not_shown_over_a_newer_one(studio: UltimateAudioStudio) -> None:
    _refresh_drives(studio, [("F:\\", "USB F", "FAT32")], announce="quiet")
    stale_scan = studio._usb_scan_id - 1

    studio._show_usb_drives(stale_scan, [DriveInfo("E:\\", "USB E", "FAT32")], "always")

    assert studio._usb_map == {"USB F": "F:\\"}


# --- Fallback conversions run through run_ffmpeg, with a time limit ---------------------------------


def _ffmpeg_failing_to_level(args: list[str], **_kwargs: object) -> SimpleNamespace:
    """Stands in for run_ffmpeg: a run that levels the volume ("-af") fails, a plain one succeeds."""
    if "-af" in args:
        return SimpleNamespace(returncode=1, stdout="", stderr="loudnorm failed")
    Path(args[-1]).write_bytes(b"converted")
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_usb_fallback_conversion_has_a_time_limit(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    song = _make_song(tmp_path / "library", "song0.m4a")
    done: list[ExportReport] = []
    ffmpeg = MagicMock(side_effect=_ffmpeg_failing_to_level)

    with (
        patch("app.services.exporter.measure_loudnorm", return_value=None),
        patch("app.services.exporter._encode_mp3", return_value=False),  # levelling failed
        patch("app.services.exporter.run_ffmpeg", ffmpeg),
    ):
        exporter.usb_export_worker(str(drive), "Trip", [str(song)], normalize=True, on_success=done.append)

    assert done == [ExportReport(total=1, exported=1, not_leveled=("song0.m4a",))]
    assert (drive / "01 - song0.mp3").read_bytes() == b"converted"
    assert ffmpeg.call_args.kwargs["timeout"] > 0
    assert "0:v?" not in ffmpeg.call_args.args[0]  # the last try leaves the cover picture out


def test_usb_song_that_cannot_be_converted_is_skipped_cleanly(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    song = _make_song(tmp_path / "library", "song0.wma")
    done: list[ExportReport] = []

    with (
        patch("app.services.exporter._encode_mp3", return_value=False),
        patch("app.services.exporter.run_ffmpeg", return_value=SimpleNamespace(returncode=1, stdout="", stderr="bad")),
    ):
        exporter.usb_export_worker(str(drive), "Trip", [str(song)], on_success=done.append)

    assert done == [
        ExportReport(total=1, exported=0, skipped=("song0.wma (could not be converted; the file may be damaged)",))
    ]
    assert list(drive.iterdir()) == []  # no half-made track


def test_cd_track_that_fails_without_levelling_is_not_converted_twice(tmp_path: Path) -> None:
    cd = tmp_path / "cd"
    cd.mkdir()
    song = _make_song(tmp_path / "library")
    done: list[ExportReport] = []
    failed = SimpleNamespace(returncode=1, stdout="", stderr="Invalid data found when processing input")

    with patch("app.services.exporter.run_ffmpeg", return_value=failed) as ffmpeg:
        exporter.cd_export_worker(str(cd), [str(song)], on_success=done.append)

    assert ffmpeg.call_count == 1  # a second, identical run could only fail the same way
    assert done == [
        ExportReport(total=1, exported=0, skipped=("song0 (could not be converted; the file may be damaged)",))
    ]
    assert list(cd.iterdir()) == []
