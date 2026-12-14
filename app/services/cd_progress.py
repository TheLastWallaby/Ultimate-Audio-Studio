"""Map Windows disc-at-once write notifications to playlist progress."""

from __future__ import annotations

import logging
from bisect import bisect_right
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pythoncom
import pywintypes
from win32com.client import connect
from win32com.client.dynamic import Dispatch
from win32com.server.util import wrap

from app.services.exporter import ProgressFn, StatusFn

logger = logging.getLogger(__name__)

# DDiscFormat2RawCDEvents and its Update dispatch ID from the IMAPI2 type library.
_EVENTS = pywintypes.IID("{27354142-7F64-5B0F-8F00-5D77AFBE261E}")
_WRITING = 2


@dataclass(slots=True, frozen=True)
class RawImage:
    """Disc image with the exact track positions Windows used for its table of contents."""

    path: Path
    starts: tuple[int, ...]
    leadout: int


class BurnProgress:
    """Listen to the recorder while WriteMedia is blocking the worker thread."""

    _public_methods_ = ["Update"]
    _dispid_to_func_ = {512: "Update"}

    def __init__(self, image: RawImage, progress: ProgressFn, status: StatusFn) -> None:
        self._image = image
        self._progress = progress
        self._status = status
        self._last = -1
        self._song = 0
        self._active = False

    def _query_interface_(self, requested: object) -> object:
        # The connection point requests its event IID, which uses IDispatch.
        return wrap(self) if requested == _EVENTS else 0

    def Update(self, _sender: object, data: object) -> None:
        """Report only sectors written, excluding lead-in, buffered reads and stale events."""
        if not self._active:
            return
        try:
            event = Dispatch(data)
            if event.CurrentAction != _WRITING:
                return
            sector = int(event.LastWrittenLba)
            if sector <= self._last:
                return
            self._last = sector
            song = bisect_right(self._image.starts, sector)
            if song != self._song:
                self._song = song
                self._status(f"Burning song {song} of {len(self._image.starts)}")
            fraction = min(1.0, (sector + 1) / self._image.leadout)
            self._progress(50 + 48 * fraction)
        except Exception:
            # A broken event must never abort a disc already being written.
            logger.exception("Could not read CD writing progress")

    @contextmanager
    def listen(self, writer: object) -> Iterator[bool]:
        """Disconnect on every exit, keeping recording available if events are unsupported."""
        try:
            connection = connect.SimpleConnection(writer, self, _EVENTS)
        except (pythoncom.com_error, AttributeError, TypeError):
            logger.exception("Windows could not provide CD write notifications")
            yield False
            return
        self._active = True
        try:
            yield True
        finally:
            self._active = False
            try:
                connection.Disconnect()
            except pythoncom.com_error:
                logger.exception("Could not disconnect CD write notifications")
