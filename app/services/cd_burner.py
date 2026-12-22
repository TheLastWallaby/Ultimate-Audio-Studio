"""Record audio CDs with Windows IMAPI2 on a single COM worker thread."""

from __future__ import annotations

import contextlib
import logging
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

import pythoncom
from win32com.client.dynamic import Dispatch
from win32com.shell import shell
from win32com.storagecon import STGM_READ, STGM_SHARE_DENY_WRITE

from app.core.process_utils import CancelToken
from app.services.cd_progress import BurnProgress, RawImage
from app.services.cd_text import LEAD_IN, LEAD_OUT, PREGAP, RAW_BYTES, DiscText, disc_text, write_image
from app.services.exporter import ExportReport, ProgressFn, StatusFn, encode_cd_track, measure_loudnorm, stays_quieter
from app.services.parallel import encoders_at_once, in_order

logger = logging.getLogger(__name__)
SECTOR_BYTES = 2352
TOO_LONG = "These songs won’t fit on one CD. Remove a song or two and try again."
BLANK_DISC = "Insert a blank CD-R in your CD burner, wait a few seconds, then click Burn Audio CD again."


class BurnError(Exception):
    """A problem with instructions that can be shown directly to the user."""


class _RawWriter(Protocol):
    RequestedSectorType: int
    LastPossibleStartOfLeadout: int

    def PrepareMedia(self) -> None: ...
    def WriteMedia(self, stream: object) -> None: ...
    def ReleaseMedia(self) -> None: ...


class _Writer(Protocol):
    Recorder: object
    FreeSectorsOnMedia: int

    def PrepareMedia(self) -> None: ...
    def AddAudioTrack(self, stream: object) -> None: ...
    def ReleaseMedia(self) -> None: ...


def open_stream(path: Path) -> object:
    """Open a read-only COM IStream without loading a whole CD into memory."""
    return shell.SHCreateStreamOnFileEx(str(path), STGM_READ | STGM_SHARE_DENY_WRITE, 0, False)


def _blank_writer() -> _Writer:
    master = Dispatch("IMAPI2.MsftDiscMaster2")
    found: _Writer | None = None
    supported = False
    for index in range(master.Count):
        try:
            recorder = Dispatch("IMAPI2.MsftDiscRecorder2")
            recorder.InitializeDiscRecorder(master.Item(index))
            writer = Dispatch("IMAPI2.MsftDiscFormat2TrackAtOnce")
            if not writer.IsRecorderSupported(recorder):
                continue
            supported = True
            writer.ClientName = "Ultimate Audio Studio"
            writer.Recorder = recorder
            if not writer.IsCurrentMediaSupported(recorder) or not writer.MediaPhysicallyBlank:
                continue
        except pythoncom.com_error:
            logger.exception("Could not inspect CD drive %s", index)
            continue
        if found is not None:
            raise BurnError("Leave a blank CD in just one drive, then click Burn Audio CD again.")
        found = writer
    if found is None:
        if supported:
            raise BurnError(BLANK_DISC)
        raise BurnError("No CD burner was found. Connect a drive that can write CDs and try again.")
    return found


def _pad_track(path: Path) -> int:
    size = path.stat().st_size
    if not size or size % 4:
        raise BurnError("A song could not be read completely. Check your songs and try again.")
    # IMAPI counts at least four seconds per track and inserts two seconds between tracks.
    sectors = max(300, (size + SECTOR_BYTES - 1) // SECTOR_BYTES)
    with path.open("ab") as output:
        output.write(bytes(sectors * SECTOR_BYTES - size))
    return sectors


# IMAPI_FORMAT2_RAW_CD_SUBCODE_IS_RAW carries all 96 subchannel bytes.
_RAW_96 = 3
_AUDIO_ONLY = "This CD has the music only. To include song names, use a burner that supports CD-Text."


def _raw_writer(writer: _Writer) -> _RawWriter | None:
    recorder = writer.Recorder
    raw = Dispatch("IMAPI2.MsftDiscFormat2RawCD")
    if not raw.IsRecorderSupported(recorder):
        return None
    raw.ClientName = "Ultimate Audio Studio"
    raw.Recorder = recorder
    if _RAW_96 not in raw.SupportedSectorTypes or not raw.IsCurrentMediaSupported(recorder):
        return None
    if not raw.MediaPhysicallyBlank:
        raise BurnError(BLANK_DISC)
    return cast(_RawWriter, raw)


def _raw_image(tracks: Sequence[Path], text: DiscText, token: CancelToken) -> RawImage:
    creator = Dispatch("IMAPI2.MsftRawCDImageCreator")
    creator.ResultingImageType = _RAW_96
    creator.DisableGaplessAudio = True
    stream = None
    try:
        starts: list[int] = []
        for track in tracks:
            if token.is_set():
                raise InterruptedError
            number = creator.AddTrack(0, open_stream(track))
            starts.append(int(creator.TrackInfo(number).StartingLba))
        leadout = int(creator.StartOfLeadout)
        image = tracks[0].with_name("disc.bin")
        required = (LEAD_IN + PREGAP + leadout + LEAD_OUT) * RAW_BYTES
        if shutil.disk_usage(image.parent).free < required:
            raise BurnError("There isn’t enough space on this computer to prepare the CD. Free up 2 GB and try again.")
        stream = creator.CreateResultImage().QueryInterface(pythoncom.IID_IStream)
        write_image(image, stream, text, leadout, token)
        return RawImage(image, tuple(starts), leadout)
    finally:
        # Drop the COM file handles even if the exception traceback retains this frame.
        stream = None
        creator = None


def _write_image(
    raw: _RawWriter, image: RawImage, begin: Callable[[], bool], progress: ProgressFn, status: StatusFn
) -> None:
    if not begin():
        raise InterruptedError
    raw.PrepareMedia()
    try:
        raw.RequestedSectorType = _RAW_96
        if image.leadout > raw.LastPossibleStartOfLeadout:
            raise BurnError(TOO_LONG)
        status("Burning music and song names")
        with BurnProgress(image, progress, status).listen(raw):
            raw.WriteMedia(open_stream(image.path))
        progress(98)
        status("Finishing the CD")
    finally:
        raw.ReleaseMedia()


def _record_disc(
    writer: _Writer,
    tracks: list[Path],
    sectors: int,
    files: Sequence[str],
    playlist: str,
    token: CancelToken,
    begin: Callable[[], bool],
    progress: ProgressFn,
    status: StatusFn,
) -> str:
    # Only fall back before preparing the drive. A write failure can leave a partial disc.
    if token.is_set():
        raise InterruptedError
    try:
        raw = _raw_writer(writer)
    except pythoncom.com_error:
        logger.exception("Windows could not prepare CD-Text")
        raw = None
    if raw is None:
        _record(writer, tracks, sectors, begin, progress, status)
        return _AUDIO_ONLY
    status("Adding song names")
    text = disc_text(files, playlist)
    image = _raw_image(tracks, text, token)
    if token.is_set():
        raise InterruptedError
    _write_image(raw, image, begin, progress, status)
    if text.simplified:
        return "Some names were shortened or adjusted to fit on the CD."
    return ""


def _record(
    writer: _Writer, tracks: list[Path], sectors: int, begin: Callable[[], bool], progress: ProgressFn, status: StatusFn
) -> None:
    streams: list[object] = []
    try:
        for track in tracks:
            streams.append(open_stream(track))
        if not begin():
            raise InterruptedError
        # PrepareMedia locks the drive and rejects a swapped, nonblank disc.
        writer.PrepareMedia()
        try:
            if sectors > writer.FreeSectorsOnMedia:
                raise BurnError(TOO_LONG)
            for index in range(len(streams)):
                status(f"Burning song {index + 1} of {len(streams)}")
                writer.AddAudioTrack(streams[index])
                progress(50 + 48 * (index + 1) / len(streams))
            status("Finishing the CD")
        finally:
            # Track-at-once finalizes by default. A failed close must never report success.
            writer.ReleaseMedia()
    finally:
        streams.clear()


@dataclass(slots=True, frozen=True)
class _Prepared:
    """A song converted to raw CD audio."""

    path: Path
    sectors: int
    levelled: bool
    quieter: bool


def _prepare(song: Path, path: Path, normalize: bool, token: CancelToken) -> _Prepared:
    """Convert one song to raw CD audio at ``path``; raises BurnError when that is not possible."""
    if token.is_set():
        raise InterruptedError
    stats = measure_loudnorm(str(song), cancel_event=token) if normalize else None
    if token.is_set():
        raise InterruptedError
    levelled = encode_cd_track(song, path, normalize, stats, token)
    if token.is_set():
        raise InterruptedError
    if levelled is None:
        raise BurnError(f"Couldn’t prepare {song.name}. Check that it plays or remove it and try again.")
    return _Prepared(path, _pad_track(path), levelled, levelled and stays_quieter(stats))


def burn_cd(
    files: Sequence[str],
    normalize: bool,
    token: CancelToken,
    begin: Callable[[], bool],
    progress: ProgressFn,
    status: StatusFn,
    playlist: str = "Audio CD",
) -> ExportReport:
    """Stage every track privately before committing to the first write."""
    if not files or len(files) > 99:
        raise BurnError("Choose between 1 and 99 songs for one audio CD.")
    writer: _Writer | None = None
    pythoncom.CoInitialize()
    try:
        if token.is_set():
            raise InterruptedError
        writer = _blank_writer()
        tracks: list[Path] = []
        originals: list[str] = []
        quieter: list[str] = []
        sectors = 150 * (len(files) - 1)
        with tempfile.TemporaryDirectory(prefix="uas_cd_", ignore_cleanup_errors=True) as folder:

            def _convert(numbered: tuple[int, str], halt: CancelToken) -> _Prepared:
                index, name = numbered
                return _prepare(Path(name), Path(folder) / f"{index}.pcm", normalize, halt)

            songs = list(enumerate(files, 1))
            status(f"Preparing song 1 of {len(files)}")
            # Only the conversion runs on other threads: the recorder belongs to this one (COM).
            with contextlib.closing(in_order(_convert, songs, encoders_at_once(), token.is_set)) as results:
                for (index, name), result in zip(songs, results, strict=False):
                    if token.is_set():
                        raise InterruptedError
                    track = result.result()
                    if not track.levelled:
                        originals.append(Path(name).name)
                    elif track.quieter:
                        quieter.append(Path(name).name)
                    sectors += track.sectors
                    if sectors > 80 * 60 * 75:
                        raise BurnError(TOO_LONG)
                    tracks.append(track.path)
                    progress(50 * index / len(files))
                    if index < len(files):
                        status(f"Preparing song {index + 1} of {len(files)}")
            note = _record_disc(writer, tracks, sectors, files, playlist, token, begin, progress, status)
        progress(100)
        return ExportReport(len(files), len(tracks), not_leveled=tuple(originals), cd_note=note, quieter=tuple(quieter))
    except pythoncom.com_error as err:
        logger.exception("Windows CD recording failed")
        raise BurnError(
            "Windows couldn’t finish the CD. It may be incomplete. Close other programs using the drive and try a new blank CD-R."
        ) from err
    finally:
        writer = None
        pythoncom.CoUninitialize()
