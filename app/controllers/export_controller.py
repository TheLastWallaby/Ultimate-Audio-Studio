"""Export controller managing USB flash drive validation/export and CD staging/export."""

from __future__ import annotations

import concurrent.futures
import logging
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from app.config import log_error, sanitize_filename
from app.core.task_manager import task_mgr
from app.platform_utils import safely_eject_usb_drive
from app.services.cd_burner import burn_cd
from app.services.export_files import leftover_bytes
from app.services.exporter import ExportReport, find_previous_export, usb_export_worker

logger = logging.getLogger(__name__)

DurationFn = Callable[[str], float]
# Generous for the VBR V2 MP3s the export encodes (about 190 kbit/s on average, so about 24 000).
_MP3_EXPORT_BYTES_PER_SEC = 30_000
# CD audio: 44 100 samples a second, two channels, two bytes each.
_CD_BYTES_PER_SEC = 176_400
_SPARE_BYTES = 15 * 1024 * 1024


@dataclass(slots=True, frozen=True)
class UsbTarget:
    """What is on a USB drive before an export, read on a worker (a drive can take seconds to answer)."""

    connected: bool  # the drive is still there
    previous: tuple[str, ...] = ()  # files an earlier export of this playlist left on it
    previous_bytes: int = 0  # the space those files take
    # Includes what interrupted exports left behind, which the next export removes first. None when
    # the drive would not say.
    free_bytes: int | None = None


@dataclass(slots=True, frozen=True)
class CdTarget:
    """Temporary space and playlist length checked before recording."""

    duration: float
    needed: int
    has_space: bool
    free_bytes: int


class ExportController:
    """Manages pre-flight checks and background workers for USB and CD audio exports.

    One export runs at a time; :meth:`cancel` stops it (the running FFmpeg is killed at once).
    """

    def __init__(self, app: object) -> None:
        self.app = app
        self._cancel_event = threading.Event()
        self._burn_lock = threading.Lock()
        self._writing = False
        self._usb_export: concurrent.futures.Future[object] | None = None

    @property
    def writing_cd(self) -> bool:
        """Whether interrupting the drive could ruin the disc."""
        with self._burn_lock:
            return self._writing

    def cancel(self) -> bool:
        """Stop preparation unless the recorder has already committed to writing."""
        with self._burn_lock:
            if self._writing:
                return False
            self._cancel_event.set()
            return True

    def wait_for_usb_export(self, timeout: float) -> None:
        """Give a cancelled USB export up to ``timeout`` seconds to remove its half-made songs."""
        if self._usb_export is not None:
            concurrent.futures.wait([self._usb_export], timeout=timeout)

    def _new_job(self) -> threading.Event:
        self._cancel_event = threading.Event()
        return self._cancel_event

    def get_cd_burn_folder(self) -> Path:
        """Return the volume used by the worker's private temporary directory."""
        return Path(tempfile.gettempdir())

    @staticmethod
    def usb_playlist_folder(drive_root: str, playlist_name: str) -> str:
        """Folder on the drive that holds this playlist's songs."""
        return os.path.join(drive_root, sanitize_filename(playlist_name or "Playlist"))

    @staticmethod
    def previous_export_files(folder: str) -> list[str]:
        """Songs and playlist files an earlier export left in ``folder``."""
        return find_previous_export(folder)

    def inspect_usb_target(self, drive_root: str, playlist_name: str) -> UsbTarget:
        """Read what an export needs to know about the drive (worker threads only)."""
        root = Path(drive_root)
        try:
            if not root.exists():
                return UsbTarget(connected=False)
            previous = find_previous_export(self.usb_playlist_folder(drive_root, playlist_name))
            previous_bytes = sum(Path(name).stat().st_size for name in previous)
        except OSError as err:  # pulled out while it was being read
            logger.warning("The USB drive %s could not be read: %s", drive_root, err)
            return UsbTarget(connected=False)
        try:
            leftovers = leftover_bytes(Path(self.usb_playlist_folder(drive_root, playlist_name)))
            free: int | None = shutil.disk_usage(root).free + leftovers
        except OSError as err:
            logger.warning("The free space on %s could not be read: %s", drive_root, err)
            free = None
        return UsbTarget(True, tuple(previous), previous_bytes, free)

    def inspect_cd_target(self, files: Sequence[str], duration_fn: DurationFn) -> CdTarget:
        """Estimate temporary space on a worker."""
        folder = self.get_cd_burn_folder()
        duration = self.get_playlist_duration(files, duration_fn)
        needed = int(duration * _CD_BYTES_PER_SEC) + _SPARE_BYTES
        has_space, free = self.check_usb_space(str(folder), needed)
        return CdTarget(duration, needed, has_space, free)

    @staticmethod
    def is_ntfs(fs_type: str | None) -> bool:
        """Check if filesystem type is NTFS."""
        return (fs_type or "").upper() == "NTFS"

    def estimate_playlist_bytes(
        self, playlist_files: Sequence[str], duration_fn: DurationFn | None = None, normalize: bool = False
    ) -> int:
        """Estimate the bytes a USB export needs on the drive, with 15 MB to spare.

        A song that is copied counts with its size. One that is converted to MP3 (anything that is not
        an MP3, and every song when the volume is evened out) counts by its length: a FLAC or WAV is
        several times the size of the MP3 made from it, and counting the file refused exports that
        would have fitted. Songs that are missing are skipped by the export and count for nothing.
        """
        total = 0
        for name in playlist_files:
            song = Path(name)
            try:
                size = song.stat().st_size
            except OSError:
                continue
            seconds = duration_fn(name) if duration_fn else 0.0
            encoded = int(seconds * _MP3_EXPORT_BYTES_PER_SEC)
            if song.suffix.lower() != ".mp3":
                total += encoded if seconds > 0 else size
            elif normalize:
                total += max(size, encoded)  # re-encoded, or copied as it is when already level
            else:
                total += size
        return max(total + 15 * 1024 * 1024, 20 * 1024 * 1024)

    def check_usb_space(self, dest_folder: str, required_bytes: int, freed_bytes: int = 0) -> tuple[bool, int]:
        """Check if destination has room, counting ``freed_bytes`` that will be deleted first."""
        try:
            free = shutil.disk_usage(dest_folder).free + max(0, freed_bytes)
            return (free >= required_bytes), free
        except Exception as e:
            log_error(f"check_usb_space: {e}")
            return True, 0

    def get_playlist_duration(self, playlist_files: Sequence[str], duration_fn: DurationFn | None) -> float:
        """Calculate total seconds for all files in playlist."""
        return sum(duration_fn(f) if duration_fn else 0.0 for f in playlist_files)

    def start_usb_export(
        self,
        dest_folder: str,
        playlist_name: str,
        playlist_files: Sequence[str],
        normalize: bool,
        on_progress: Callable[[float], None],
        on_status: Callable[[str], None],
        on_success: Callable[[ExportReport], None],
        on_error: Callable[[str], None],
        is_shutting_down_fn: Callable[[], bool],
        duration_fn: DurationFn,
        on_cancelled: Callable[[int, int], None] | None = None,
        clear_existing: bool = False,
    ) -> None:
        """Launch background USB export worker into the playlist's folder on the drive.

        Nothing on the drive is touched here: the worker creates the folder, so a drive that cannot
        be written is reported through ``on_error`` like any other export failure.
        """
        pl_dest = self.usb_playlist_folder(dest_folder, playlist_name)
        self._usb_export = task_mgr.submit_task(
            usb_export_worker,
            pl_dest,
            playlist_name,
            list(playlist_files),
            normalize,
            on_progress,
            on_status,
            on_success,
            on_error,
            is_shutting_down_fn,
            duration_fn,
            cancel_event=self._new_job(),
            on_cancelled=on_cancelled,
            clear_existing=clear_existing,
        )

    def start_cd_export(
        self,
        playlist_files: Sequence[str],
        normalize: bool,
        on_progress: Callable[[float], None],
        on_status: Callable[[str], None],
        on_writing: Callable[[], None],
        on_success: Callable[[ExportReport], None],
        on_error: Callable[[Exception], None],
        is_shutting_down_fn: Callable[[], bool],
        playlist: str,
    ) -> bool:
        """Serialize Stop and Close with the transition to irreversible writing."""
        token = self._new_job()
        files = tuple(playlist_files)

        def begin() -> bool:
            with self._burn_lock:
                if token.is_set() or is_shutting_down_fn():
                    return False
                self._writing = True
            on_writing()
            return True

        def worker() -> ExportReport:
            try:
                if is_shutting_down_fn():
                    raise InterruptedError
                return burn_cd(files, normalize, token, begin, on_progress, on_status, playlist)
            finally:
                with self._burn_lock:
                    self._writing = False

        return task_mgr.submit_task(worker, on_success=on_success, on_error=on_error) is not None

    def eject_usb_drive(self, drive_root: str) -> tuple[bool, str]:
        """Safely flush buffers and eject USB drive."""
        ok, msg = safely_eject_usb_drive(drive_root)
        return bool(ok), str(msg)
