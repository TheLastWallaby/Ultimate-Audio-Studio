"""Export controller managing USB flash drive validation/export and CD staging/export."""

from __future__ import annotations

import logging
import os
import shutil
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from app.config import log_error, sanitize_filename
from app.core.task_manager import task_mgr
from app.platform_utils import get_desktop_dir, safely_eject_usb_drive
from app.services.exporter import ExportReport, cd_export_worker, find_previous_export, usb_export_worker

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
    free_bytes: int | None = None  # None when the drive would not say


@dataclass(slots=True, frozen=True)
class CdTarget:
    """CD folder and capacity checks made before asking the export questions."""

    folder: Path
    previous: tuple[str, ...]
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

    def cancel(self) -> None:
        """Stop the running export after cleaning up the song it was working on."""
        self._cancel_event.set()

    def _new_job(self) -> threading.Event:
        self._cancel_event = threading.Event()
        return self._cancel_event

    def get_cd_burn_folder(self) -> str:
        """Locate or create standard CD burn folder on user's true Windows Desktop."""
        desktop = get_desktop_dir()
        cd_folder = os.path.join(desktop, "My_CD_Burn_Folder")
        os.makedirs(cd_folder, exist_ok=True)
        return cd_folder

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
            free: int | None = shutil.disk_usage(root).free
        except OSError as err:
            logger.warning("The free space on %s could not be read: %s", drive_root, err)
            free = None
        return UsbTarget(True, tuple(previous), previous_bytes, free)

    def inspect_cd_target(self, files: Sequence[str], duration_fn: DurationFn) -> CdTarget:
        """Read the burn folder and compute the duration and capacity once on a worker."""
        folder = self.get_cd_burn_folder()
        previous = tuple(self.previous_export_files(folder))
        duration = self.get_playlist_duration(files, duration_fn)
        needed = int(duration * _CD_BYTES_PER_SEC) + _SPARE_BYTES
        has_space, free = self.check_usb_space(folder, needed)
        return CdTarget(Path(folder), previous, duration, needed, has_space, free)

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
        task_mgr.submit_task(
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
        cd_folder: str,
        playlist_files: Sequence[str],
        normalize: bool,
        on_progress: Callable[[float], None],
        on_status: Callable[[str], None],
        on_success: Callable[[ExportReport], None],
        on_error: Callable[[str], None],
        is_shutting_down_fn: Callable[[], bool],
        on_cancelled: Callable[[int, int], None] | None = None,
        clear_existing: bool = False,
    ) -> None:
        """Launch background CD WAV export worker; ``clear_existing`` removes an earlier export's tracks first."""
        task_mgr.submit_task(
            cd_export_worker,
            cd_folder,
            list(playlist_files),
            normalize,
            on_progress,
            on_status,
            on_success,
            on_error,
            is_shutting_down_fn,
            cancel_event=self._new_job(),
            on_cancelled=on_cancelled,
            clear_existing=clear_existing,
        )

    def eject_usb_drive(self, drive_root: str) -> tuple[bool, str]:
        """Safely flush buffers and eject USB drive."""
        ok, msg = safely_eject_usb_drive(drive_root)
        return bool(ok), str(msg)
