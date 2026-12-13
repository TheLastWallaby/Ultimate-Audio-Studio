"""Regression coverage for export ownership, recovery, and Windows file locks."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from export_fixture import previous_export

from app import platform_utils
from app.controllers import library_controller
from app.controllers.library_controller import LibraryController
from app.controllers.playlist_controller import PlaylistController, last_good_path
from app.services import export_files, exporter
from app.ui.features.export import export_problems


def _files(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def _song(folder: Path) -> Path:
    source = folder / "Song.mp3"
    source.write_bytes(b"new recording")
    return source


def test_replace_preserves_lookalikes_and_changed_files(tmp_path: Path) -> None:
    """Numbered files and modified exports belong to the user."""
    drive = tmp_path / "drive"
    drive.mkdir()
    previous_export(drive, "01 - Old.mp3", "02 - Changed.mp3")
    for name in ("02 - Changed.mp3", "09 - Family.mp3", "00_Personal.m3u", "01 - Song.mp3.partial"):
        (drive / name).write_bytes(b"family")
    reports: list[exporter.ExportReport] = []
    exporter.usb_export_worker(
        str(drive), "Trip", [str(_song(tmp_path))], clear_existing=True, on_success=reports.append
    )
    assert not (drive / "01 - Old.mp3").exists()
    assert list(_files(drive).values()).count(b"family") == 4
    assert "Changed.mp3" in export_problems(reports[0])


def test_keep_preserves_songs_and_both_playlist_files(tmp_path: Path) -> None:
    """New playlists must point to the new copies."""
    drive = tmp_path / "drive"
    song = _song(tmp_path)
    exporter.usb_export_worker(str(drive), "Trip", [str(song)])
    before = _files(drive)
    song.write_bytes(b"other")
    reports: list[exporter.ExportReport] = []
    exporter.usb_export_worker(str(drive), "Trip", [str(song)], on_success=reports.append)
    for name, contents in before.items():
        if name != export_files.MANIFEST:
            assert (drive / name).read_bytes() == contents
    assert (drive / "01 - Song (2).mp3").read_bytes() == b"other"
    for name in (reports[0].playlist_file, "00_Trip (2).m3u8"):
        assert "01 - Song (2).mp3" in (drive / name).read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("shutdown", [True, False])
def test_stopping_during_conversion_preserves_old_export(tmp_path: Path, shutdown: bool) -> None:
    """A late encoder callback must not remove the prior track."""
    drive = tmp_path / "drive"
    drive.mkdir()
    previous_export(drive, "01 - Song.mp3", "00_Trip.m3u")
    before = _files(drive)
    stop = threading.Event()
    cancelled: list[int] = []

    def cancel(*_args: object) -> bool:
        stop.set()
        return False

    with patch.object(exporter, "measure_loudnorm", return_value=None), patch.object(exporter, "_encode_mp3", cancel):
        exporter.usb_export_worker(
            str(drive),
            "Trip",
            [str(_song(tmp_path))],
            normalize=True,
            clear_existing=True,
            cancel_event=None if shutdown else stop,
            is_shutting_down_fn=stop.is_set if shutdown else None,
            on_cancelled=lambda count, _total: cancelled.append(count),
        )
    assert _files(drive) == before
    assert cancelled == ([] if shutdown else [0])


@pytest.mark.parametrize("failure", ["empty", "playlist", "manifest", "second"])
def test_failed_replacement_preserves_every_old_file(tmp_path: Path, failure: str) -> None:
    """Failure at any stage must leave the prior export intact."""
    drive = tmp_path / "drive"
    drive.mkdir()
    previous_export(drive, "01 - Song.mp3", "00_Trip.m3u")
    before = _files(drive)
    song = _song(tmp_path)
    files = [str(song)]
    if failure == "empty":
        song.write_bytes(b"")
    if failure == "second":
        files.append(str(tmp_path / "missing.mp3"))
    reports: list[exporter.ExportReport] = []
    errors: list[str] = []
    with (
        patch.object(exporter, "_write_m3u", wraps=exporter._write_m3u) as lists,
        patch.object(export_files, "atomic_save_json", wraps=export_files.atomic_save_json) as manifest,
    ):
        if failure == "playlist":
            lists.side_effect = PermissionError()
        if failure == "manifest":
            manifest.side_effect = OSError(28, "full")
        exporter.usb_export_worker(
            str(drive), "Trip", files, clear_existing=True, on_success=reports.append, on_error=errors.append
        )
    assert _files(drive) == before
    assert errors or (reports[0].exported == 0 and export_problems(reports[0]))


def test_cd_failure_and_keep(tmp_path: Path) -> None:
    """A bad encode and a same-name CD track both preserve the previous recording."""
    cd = tmp_path / "cd"
    cd.mkdir()
    previous_export(cd, "01 - Song.wav")
    before = _files(cd)
    song = _song(tmp_path)
    with patch.object(exporter, "run_ffmpeg", return_value=SimpleNamespace(returncode=1, stderr="failed")):
        exporter.cd_export_worker(str(cd), [str(song)], clear_existing=True)
    assert _files(cd) == before

    def encode(args: list[str], **_kwargs: object) -> SimpleNamespace:
        Path(args[-1]).write_bytes(b"RIFF")
        return SimpleNamespace(returncode=0, stderr="")

    with patch.object(exporter, "run_ffmpeg", encode):
        exporter.cd_export_worker(str(cd), [str(song)])
    assert (cd / "01 - Song.wav").read_bytes() == b"x"
    assert (cd / "01 - Song (2).wav").read_bytes() == b"RIFF"


@pytest.mark.parametrize("malformed", [{}, {"Trip": "song.mp3"}, {"Trip": ["song.mp3", None]}])
def test_malformed_playlists_do_not_replace_good_backup(tmp_path: Path, malformed: object) -> None:
    """Restore the good copy and keep malformed data available for recovery."""
    path = tmp_path / "lists.json"
    ctrl = PlaylistController(None)
    good = {"Trip": ["a.mp3", "b.mp3"]}
    path.write_text(json.dumps(good), encoding="utf-8")
    ctrl.load(path)
    path.write_text(json.dumps(malformed), encoding="utf-8")
    result = ctrl.load(path)
    assert result.restored_from_backup and result.damaged_copy
    assert json.loads(result.damaged_copy.read_text(encoding="utf-8")) == malformed
    assert ctrl.save(path)
    assert ctrl.playlists == good == json.loads(last_good_path(path).read_text(encoding="utf-8"))


def test_failed_quarantine_blocks_later_saves(tmp_path: Path) -> None:
    """Shutdown must not overwrite an unreadable file once its lock clears."""
    path = tmp_path / "lists.json"
    path.write_bytes(b"broken")
    ctrl = PlaylistController(None)
    with patch.object(Path, "replace", side_effect=PermissionError()):
        assert ctrl.load(path).saving_blocked
    assert not ctrl.save(path)
    assert path.read_bytes() == b"broken"


def test_unavailable_recycling_preserves_staged_and_new_songs(tmp_path: Path) -> None:
    """No deletion may bypass the Recycle Bin."""
    song = _song(tmp_path)
    staged = tmp_path / ".undo_trash" / "batch" / "other.mp3"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"other")
    ctrl = LibraryController(None)
    with patch.object(library_controller, "_send2trash", None):
        with pytest.raises(OSError):
            ctrl.stage_delete_many([str(song)], {})
        assert ctrl.recover_stranded_deletes(tmp_path) == 0
    assert song.read_bytes() == b"new recording"
    assert staged.read_bytes() == b"other"


@pytest.mark.parametrize("locked", ["backup", "song"])
def test_rename_preserves_both_files_when_locked(tmp_path: Path, locked: str) -> None:
    """Locked files must not break the link to the original."""
    song = _song(tmp_path)
    backup = tmp_path / "Song.mp3.original.bak"
    backup.write_bytes(b"original")
    lists = {"Trip": [str(song)]}
    before = _files(tmp_path)
    target = "pathlib.Path.rename" if locked == "backup" else "os.replace"
    with patch(target, side_effect=PermissionError()), pytest.raises(PermissionError):
        LibraryController(None).rename_file(str(song), "New.mp3", lists)
    assert _files(tmp_path) == before
    assert lists == {"Trip": [str(song)]}


@pytest.mark.skipif(platform_utils.os.name != "nt", reason="Windows process trees")
def test_taskkill_failure_is_reported() -> None:
    """A parent exiting alone does not confirm that the child stopped."""
    proc = MagicMock(pid=123)
    proc.poll.return_value = None
    with patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, "taskkill")) as run:
        assert not platform_utils.kill_process_tree(proc)
    assert run.call_count == 2 and run.call_args.kwargs["check"]
    proc.kill.assert_called_once()


def test_old_export_used_as_source_cannot_be_removed(tmp_path: Path) -> None:
    """Exporting a playlist from the destination folder must not break the playlist."""
    previous_export(tmp_path, "01 - Song.mp3")
    source = tmp_path / "01 - Song.mp3"
    reports: list[exporter.ExportReport] = []
    exporter.usb_export_worker(str(tmp_path), "Trip", [str(source)], clear_existing=True, on_success=reports.append)
    assert source.read_bytes() == b"x"
    assert reports[0].exported == 1
    assert "source song" in export_problems(reports[0])


def test_stop_during_publication_rolls_back_only_new_files(tmp_path: Path) -> None:
    """Stop after the first rename and before the manifest swap."""
    drive = tmp_path / "drive"
    drive.mkdir()
    previous_export(drive, "01 - Song.mp3", "00_Trip.m3u")
    before = _files(drive)
    stop = threading.Event()
    publish = export_files._publish

    def publish_then_stop(source: Path, target: Path) -> None:
        publish(source, target)
        stop.set()

    cancelled: list[int] = []
    with patch.object(export_files, "_publish", publish_then_stop):
        exporter.usb_export_worker(
            str(drive),
            "Trip",
            [str(_song(tmp_path))],
            clear_existing=True,
            cancel_event=stop,
            on_cancelled=lambda count, _total: cancelled.append(count),
        )
    assert cancelled == [0]
    assert _files(drive) == before


def test_unrecognized_manifest_is_preserved(tmp_path: Path) -> None:
    """A foreign or damaged record must never authorize deletion."""
    drive = tmp_path / "drive"
    drive.mkdir()
    (drive / export_files.MANIFEST).write_bytes(b"unrelated")
    (drive / "01 - Song.mp3").write_bytes(b"personal")
    before = _files(drive)
    errors: list[str] = []
    exporter.usb_export_worker(str(drive), "Trip", [str(_song(tmp_path))], clear_existing=True, on_error=errors.append)
    assert errors and _files(drive) == before
