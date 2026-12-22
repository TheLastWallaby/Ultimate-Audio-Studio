"""Export services for USB flash drives (with loudness normalization and M3U playlists) and CD burning."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import math
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from app.config import log_error, run_ffmpeg, sanitize_filename
from app.core.cache_manager import cache_mgr
from app.core.errors import friendly_error
from app.core.file_utils import copy_file_atomic, fsync_file, replace_with_retry
from app.core.process_utils import CancelToken
from app.services.export_files import (
    NO_EARLIER_EXPORT,
    STAGE_PREFIX,
    EarlierExport,
    clean_up_interrupted_exports,
    export_name,
    publish_export,
    read_earlier_export,
)
from app.services.export_files import find_previous_export as find_previous_export
from app.services.ffmpeg_args import mp3_audio_only_args, mp3_output_args
from app.services.parallel import encoders_at_once, in_order

logger = logging.getLogger(__name__)

# EBU R128-style targets used for "Make all songs equally loud".
LOUDNORM_I = -16.0
LOUDNORM_TP = -1.5
LOUDNORM_LRA = 11.0
_LOUDNORM_BASE = f"loudnorm=I={LOUDNORM_I:g}:TP={LOUDNORM_TP:g}:LRA={LOUDNORM_LRA:g}"
_LOUDNORM_KEYS = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
# Tracks already within this many LU of the target (and with safe peaks) are copied, not re-encoded.
_ALREADY_LEVEL_TOLERANCE_LU = 1.0
# How far short peaks (a drum hit) may be pressed down to make room for a louder song. More than this
# is heard as a dull, squashed sound, so such a song is made less loud than the others instead.
_MAX_PEAK_REDUCTION_DB = 6.0
# The limiter works on samples; the real peak between two of them, and after MP3 coding, is higher.
_LIMITER_CEILING_DB = -2.0
# From this difference on, a song is heard as quieter than the others.
_HEARD_AS_QUIETER_LU = 3.0
# Encoding a long track with loudnorm can take minutes on slow PCs.
_ENCODE_TIMEOUT_SEC = 900

# A track still being written ("07 - Song.mp3.partial"); one is left behind when a drive is pulled.
_PARTIAL_SUFFIX = ".partial"
# With less free space than this, no song fits on the drive any more.
_MIN_FREE_BYTES = 1024 * 1024

# Why an export stopped before the end: its drive was removed, or it is full ("" when it did not stop).
DriveProblem = Literal["", "removed", "full"]
# How loud an exported track is: as asked for, at its original volume because levelling failed, or
# levelled but still below the others.
Volume = Literal["asked", "original", "quieter"]
# What FFmpeg prints when the disk it writes to fills up.
_NO_SPACE_RE = re.compile(r"no space left on device", re.IGNORECASE)

ProgressFn = Callable[[float], None]
StatusFn = Callable[[str], None]
StopFn = Callable[[], bool]


@dataclass(slots=True, frozen=True)
class ExportReport:
    """What an export did, so the window can report it truthfully."""

    total: int  # songs in the playlist
    exported: int  # songs now in the export folder
    skipped: tuple[str, ...] = ()  # not exported (or an old file not removed), each with its reason
    not_leveled: tuple[str, ...] = ()  # exported, but without the volume levelling that was asked for
    stopped: DriveProblem = ""
    issues: tuple[str, ...] = ()
    playlist_file: str = ""
    cd_note: str = ""
    quieter: tuple[str, ...] = ()  # levelled as far as they go without harm, still below the others


ReportFn = Callable[[ExportReport], None]


def track_number_width(total: int) -> int:
    """Digits used to number exported files, so players that sort by name keep playlist order.

    With 100+ songs, two digits would sort "100 - ..." before "11 - ...".
    """
    return 3 if total >= 100 else 2


def measure_loudnorm(filepath: str, cancel_event: CancelToken | None = None) -> dict[str, str] | None:
    """Run (or reuse the cached result of) FFmpeg's loudnorm analysis pass for two-pass normalization."""
    cached = cache_mgr.get_loudnorm_stats(filepath)
    if cached and all(k in cached for k in _LOUDNORM_KEYS):
        return cached
    res = run_ffmpeg(
        ["-hide_banner", "-i", filepath, "-vn", "-af", f"{_LOUDNORM_BASE}:print_format=json", "-f", "null", "-"],
        timeout=_ENCODE_TIMEOUT_SEC,
        cancel_event=cancel_event,
    )
    if res.returncode != 0:
        return None
    match = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", res.stderr or "")
    if not match:
        return None
    try:
        raw = json.loads(match.group(0))
        stats = {k: str(raw[k]) for k in _LOUDNORM_KEYS}
        # Silent or undecodable input reports -inf; those values cannot drive a linear second pass.
        if not all(math.isfinite(float(v)) for v in stats.values()):
            return None
    except (ValueError, KeyError, TypeError):
        return None
    cache_mgr.set_loudnorm_stats(filepath, stats)
    return stats


def _leveling_gain(stats: dict[str, str]) -> float:
    """Decibels that bring a measured song to the target loudness, as far as its peaks allow."""
    peak_room = LOUDNORM_TP - float(stats["input_tp"])
    return min(LOUDNORM_I - float(stats["input_i"]), peak_room + _MAX_PEAK_REDUCTION_DB)


def loudnorm_filter(stats: dict[str, str] | None) -> str:
    """Build the filter that levels a song: one fixed gain for a measured song, else loudnorm.

    loudnorm changes the volume all the time in a song whose peaks leave no room for the full gain,
    which flattens the soft and loud parts of the music. A fixed gain keeps them; a limiter holds
    only the few peaks that would distort.
    """
    if not stats:
        return _LOUDNORM_BASE
    gain = _leveling_gain(stats)
    volume = f"volume={gain:.2f}dB"
    if float(stats["input_tp"]) + gain <= LOUDNORM_TP:
        return volume
    ceiling = 10 ** (_LIMITER_CEILING_DB / 20)
    return f"{volume},alimiter=limit={ceiling:.3f}:attack=5:release=50:level=false"


def stays_quieter(stats: dict[str, str] | None) -> bool:
    """True when a levelled song is still clearly quieter than the others, because of its peaks."""
    if not stats:
        return False
    return LOUDNORM_I - float(stats["input_i"]) - _leveling_gain(stats) >= _HEARD_AS_QUIETER_LU


def is_already_level(stats: dict[str, str] | None) -> bool:
    """True when a track already sits at the target loudness with peak headroom, so it can be copied."""
    if not stats:
        return False
    try:
        return (
            abs(float(stats["input_i"]) - LOUDNORM_I) <= _ALREADY_LEVEL_TOLERANCE_LU
            and float(stats["input_tp"]) <= LOUDNORM_TP + 0.5
        )
    except (KeyError, ValueError):
        return False


def _fsync_file(path: str) -> None:
    """Write a file's cached data through to the drive (works without administrator rights).

    Flushing the whole volume needs admin rights, so it silently did nothing for normal accounts.
    """
    try:
        with open(path, "rb+") as f:
            os.fsync(f.fileno())
    except OSError as e:
        log_error(f"fsync {path}: {e}")


def _encode_mp3(
    filepath: str | Path,
    dest_file: str | Path,
    stats: dict[str, str] | None,
    normalize: bool,
    cancel_event: CancelToken | None,
) -> bool:
    """Encode to MP3 with FFmpeg, retrying with a re-encoded cover picture; True when a file was made.

    FFmpeg writes under a ``.partial`` name that is renamed when complete, so a drive pulled out
    mid-song never leaves a cut-off track that a car stereo would play.
    """
    for cover in ("copy", "mjpeg"):
        args = ["-y", "-i", str(filepath)]
        if normalize:
            args += ["-af", loudnorm_filter(stats)]
        args += mp3_output_args(filepath, "copy" if cover == "copy" else "mjpeg", resample_44k=True)
        if _ffmpeg_to(args, Path(dest_file), "mp3", cancel_event):
            return True
        if cancel_event is not None and cancel_event.is_set():
            return False
    return False


def _ffmpeg_to(args: list[str], dest_file: Path, fmt: str, cancel_event: CancelToken | None) -> bool:
    """Run FFmpeg with ``args`` into ``dest_file`` (format ``fmt``); True when a complete file is in place.

    FFmpeg writes under a ``.partial`` name that is renamed only after a clean finish, so a failed,
    stopped or timed-out run never leaves a cut-off track under the real name. Raises
    OSError(ENOSPC) when FFmpeg ran out of disk space: that is the drive's problem, not the song's,
    and trying the song again another way (or the next song) would only fail the same way.
    """
    partial = dest_file.with_name(dest_file.name + _PARTIAL_SUFFIX)
    # The format is named because ".partial" does not tell FFmpeg which one to write.
    result = run_ffmpeg([*args, "-f", fmt, str(partial)], timeout=_ENCODE_TIMEOUT_SEC, cancel_event=cancel_event)
    if result.returncode != 0 and _NO_SPACE_RE.search(str(result.stderr)):
        with contextlib.suppress(OSError):
            partial.unlink()
        raise OSError(errno.ENOSPC, f"No space left to write {dest_file.name}")
    try:
        if result.returncode == 0 and partial.stat().st_size > 0:
            fsync_file(partial)
            replace_with_retry(partial, dest_file)
            return True
        logger.warning("FFmpeg could not make %s (code %s)", dest_file.name, result.returncode)
    except OSError as err:
        logger.warning("Track %s could not be put in place: %s", dest_file.name, err)
        if err.errno == errno.ENOSPC:
            raise
    with contextlib.suppress(OSError):
        partial.unlink()
    return False


def _drive_problem(folder: Path, err: BaseException | None = None) -> DriveProblem:
    """Why nothing more can be written to ``folder``: its drive was removed or is full ("" if neither).

    Checked after a song fails, so one unplugged or full drive ends the export with one plain
    message instead of every remaining song being measured, encoded and failed in turn.
    """
    if isinstance(err, OSError) and err.errno == errno.ENOSPC:
        return "full"
    try:
        if not folder.is_dir():
            return "removed"
        free = shutil.disk_usage(folder).free
    except OSError:
        return "removed"
    return "full" if free < _MIN_FREE_BYTES else ""


class _Unusable(Exception):
    """There is no song to export: the file is missing or empty (the message says which)."""


class _NotConvertible(Exception):
    """FFmpeg could not turn this song into a playable track, even without levelling or its picture."""


def _skip_reason(err: BaseException) -> str:
    """A short plain-language reason for the export report ("disk is full"), never raw error text."""
    if isinstance(err, _Unusable):
        return str(err)
    if isinstance(err, _NotConvertible):
        return "could not be converted; the file may be damaged"
    return friendly_error(err, "export").title.lower()


@dataclass(frozen=True, slots=True)
class _Track:
    file: Path
    title: str
    duration: float
    volume: Volume


def _write_m3u(
    folder: Path, stage: Path, playlist: str, tracks: Sequence[_Track], earlier: EarlierExport
) -> list[Path]:
    """Write the playlist files in ``stage``, under the names they will have in ``folder``."""
    name = sanitize_filename(playlist or "Playlist")
    files = []
    for ext, encoding in ((".m3u", "utf-8-sig"), (".m3u8", "utf-8")):
        path = stage / export_name(folder, f"00_{name}{ext}", earlier)
        with path.open("x", encoding=encoding) as stream:
            stream.write("#EXTM3U\n")
            for track in tracks:
                seconds = int(track.duration) if track.duration > 0 else -1
                stream.write(f"#EXTINF:{seconds},{track.title}\n{track.file.name}\n")
            stream.flush()
            os.fsync(stream.fileno())
        files.append(path)
    return files


@dataclass(frozen=True, slots=True)
class _Job:
    folder: Path
    playlist: str | None
    normalize: bool
    replace: bool
    token: CancelToken | None
    closing: StopFn | None
    duration: Callable[[str], float] | None
    earlier: EarlierExport = NO_EARLIER_EXPORT  # what this export replaces

    def stopping(self) -> bool:
        """Stop before publishing if cancelled or closing."""
        return bool((self.token and self.token.is_set()) or (self.closing and self.closing()))


def encode_cd_track(
    source: Path, dest: Path, level: bool, stats: dict[str, str] | None, token: CancelToken | None
) -> bool | None:
    """Return True for requested volume, False for fallback and None for failed conversion."""
    # IMAPI consumes raw samples. A WAV header would play as a click at the start.
    fmt = "s16le" if dest.suffix == ".pcm" else "wav"
    args = ["-y", "-i", str(source)]
    audio = ["-vn", "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le"]
    if level and _ffmpeg_to([*args, "-af", loudnorm_filter(stats), *audio], dest, fmt, token):
        return True
    if not (token and token.is_set()) and _ffmpeg_to([*args, *audio], dest, fmt, token):
        return not level
    return None


def _prepare_track(job: _Job, source: Path, dest: Path) -> Volume:
    """Copy or convert ``source`` to ``dest``; returns how loud it is compared with what was asked."""
    level = job.normalize
    stats = measure_loudnorm(str(source), cancel_event=job.token) if level else None
    if job.stopping():
        raise InterruptedError
    levelled: Volume = "quieter" if stays_quieter(stats) else "asked"
    fallback: Volume = "original" if level else "asked"
    if job.playlist is None:
        result = encode_cd_track(source, dest, level, stats, job.token)
        if result is None:
            raise _NotConvertible(source.name)
        return levelled if result else fallback
    mp3 = source.suffix.lower() == ".mp3"
    if mp3 and (not level or is_already_level(stats)):
        copy_file_atomic(source, dest)
        return "asked"
    if _encode_mp3(source, dest, stats, level, job.token):
        return levelled
    if job.stopping():
        raise InterruptedError
    if _drive_problem(job.folder):
        raise OSError("Drive unavailable")
    if mp3:
        copy_file_atomic(source, dest)
    elif not _ffmpeg_to(
        ["-y", "-i", str(source), *mp3_audio_only_args(source, resample_44k=True)], dest, "mp3", job.token
    ):
        raise _NotConvertible(source.name)
    return fallback


@dataclass(frozen=True, slots=True)
class _Batch:
    tracks: tuple[_Track, ...]
    skipped: tuple[str, ...]
    unlevelled: tuple[str, ...]
    quieter: tuple[str, ...]
    stopped: DriveProblem


def _stage_track(job: _Job, stage: Path, path: str, number: str) -> _Track:
    """Prepare one song in the private folder ``stage``, under the name it will have in the export."""
    source = Path(path)
    if job.stopping():
        raise InterruptedError
    if _drive_problem(job.folder):
        raise OSError("Drive unavailable")
    if not path or not source.is_file():
        raise _Unusable("file not found")
    if source.stat().st_size == 0:
        raise _Unusable("empty file")
    stem = sanitize_filename(source.stem)
    suffix = ".wav" if job.playlist is None else ".mp3"
    dest = stage / export_name(job.folder, f"{number} - {stem}{suffix}", job.earlier)
    volume = _prepare_track(job, source, dest)
    if job.stopping():
        raise InterruptedError
    duration = job.duration(path) if job.duration else 0.0
    return _Track(dest, stem, duration, volume)


def _songs_at_once(job: _Job, files: Sequence[str]) -> int:
    """How many songs to prepare at the same time: one when they are only copied to the drive."""
    copied = job.playlist is not None and not job.normalize
    if copied and all(name.lower().endswith(".mp3") for name in files):
        return 1  # a USB stick writes one file after another faster than several at once
    return encoders_at_once()


def _collect_tracks(
    job: _Job, stage: Path, files: Sequence[str], progress: ProgressFn | None, status: StatusFn | None
) -> _Batch:
    """Prepare every song, until Stop is pressed or the drive gives out; results are in playlist order."""
    total = len(files)
    width = track_number_width(total)
    tracks: list[_Track] = []
    skipped: list[str] = []
    unlevelled: list[str] = []
    quieter: list[str] = []
    stopped: DriveProblem = ""

    def _stage(numbered: tuple[int, str], token: CancelToken) -> _Track:
        index, path = numbered
        return _stage_track(replace(job, token=token), stage, path, f"{index:0{width}d}")

    def _announce(index: int) -> None:
        if progress:
            progress((index - 1) * 100 / total)
        if status:
            status(f"Preparing song {index} of {total}...")

    songs = list(enumerate(files, 1))
    if songs and not job.stopping():
        _announce(1)
    with contextlib.closing(in_order(_stage, songs, _songs_at_once(job, files), job.stopping)) as results:
        for (index, path), result in zip(songs, results, strict=False):
            if job.stopping():
                break
            source = Path(path)
            try:
                track = result.result()
            except (OSError, _Unusable, _NotConvertible, ValueError) as err:
                stopped = _drive_problem(job.folder, err)
                if stopped:
                    break
                logger.warning("Export of %s failed: %s", source.name, err)
                name = source.name or f"Track {index}"
                shown = source.stem if job.playlist is None and not isinstance(err, _Unusable) else name
                skipped.append(f"{shown} ({_skip_reason(err)})")
            else:
                tracks.append(track)
                if track.volume == "original":
                    unlevelled.append(source.name)
                elif track.volume == "quieter":
                    quieter.append(source.name)
            if index < total:
                _announce(index + 1)
    return _Batch(tuple(tracks), tuple(skipped), tuple(unlevelled), tuple(quieter), stopped)


def _stage_export(
    job: _Job, stage: Path, files: Sequence[str], progress: ProgressFn | None, status: StatusFn | None
) -> ExportReport:
    """Prepare the songs and playlist files in ``stage``, then publish them in one go."""
    batch = _collect_tracks(job, stage, files, progress, status)
    total = len(files)
    tracks = batch.tracks
    stopped = batch.stopped
    if not tracks or job.stopping() or stopped == "removed" or (job.replace and len(tracks) != total):
        issues_kept = (
            ("The earlier export was kept. Check the songs listed here and try again.",)
            if job.replace and tracks
            else ()
        )
        return ExportReport(total, 0, batch.skipped, stopped=stopped, issues=issues_kept)
    output = [track.file for track in tracks]
    playlist_file = ""
    if job.playlist is not None:
        try:
            lists = _write_m3u(job.folder, stage, job.playlist, tracks, job.earlier)
        except (OSError, ValueError, OverflowError) as err:
            logger.warning("Playlist write failed: %s", err)
            return ExportReport(
                total,
                0,
                batch.skipped,
                stopped=_drive_problem(job.folder, err),
                issues=("The playlist files could not be saved. Check the drive and try again.",),
            )
        output.extend(lists)
        if lists[0].name != f"00_{sanitize_filename(job.playlist or 'Playlist')}.m3u":
            playlist_file = lists[0].name
    if status:
        status("Checking and saving the exported files...")
    issues = publish_export(job.folder, output, job.replace, job.stopping, files, job.earlier)
    return ExportReport(
        total,
        len(tracks),
        batch.skipped,
        batch.unlevelled,
        stopped,
        tuple(issues),
        playlist_file,
        quieter=batch.quieter,
    )


def _run_export(
    job: _Job,
    files: Sequence[str],
    progress: ProgressFn | None,
    status: StatusFn | None,
    success: ReportFn | None,
    error: Callable[[str], None] | None,
    cancelled: Callable[[int, int], None] | None,
) -> None:
    """Do the whole export and report how it ended through exactly one of the callbacks."""
    report = ExportReport(len(files), 0)
    try:
        if not job.stopping():
            job.folder.mkdir(parents=True, exist_ok=True)
            clean_up_interrupted_exports(job.folder)
            if job.replace:
                if status:
                    status("Checking the earlier songs...")
                job = replace(job, earlier=read_earlier_export(job.folder, files, job.stopping))
            with tempfile.TemporaryDirectory(dir=job.folder, prefix=STAGE_PREFIX) as stage:
                report = _stage_export(job, Path(stage), files, progress, status)
    except Exception as err:  # last guard for the worker
        if not job.stopping():
            logger.exception("Export failed")
            if error:
                error(str(err))
            return
    if job.closing and job.closing():
        return
    if job.stopping() and not report.exported:
        if cancelled:
            cancelled(0, len(files))
        return
    if progress:
        progress(100.0)
    if success:
        success(report)


def usb_export_worker(
    dest_folder: str,
    playlist_name: str,
    files_to_export: Sequence[str],
    normalize: bool = False,
    on_progress: ProgressFn | None = None,
    on_status: StatusFn | None = None,
    on_success: ReportFn | None = None,
    on_error: Callable[[str], None] | None = None,
    is_shutting_down_fn: StopFn | None = None,
    duration_fn: Callable[[str], float] | None = None,
    cancel_event: CancelToken | None = None,
    on_cancelled: Callable[[int, int], None] | None = None,
    clear_existing: bool = False,
) -> None:
    """Prepare numbered USB tracks and playlists before retiring earlier exports."""
    job = _Job(
        Path(dest_folder), playlist_name, normalize, clear_existing, cancel_event, is_shutting_down_fn, duration_fn
    )
    _run_export(job, files_to_export, on_progress, on_status, on_success, on_error, on_cancelled)


def flush_usb_drive(dest_folder: str) -> None:
    """Write every file in ``dest_folder`` through to the drive before it is unplugged."""
    for entry in Path(dest_folder).iterdir() if os.path.isdir(dest_folder) else ():
        if entry.is_file():
            _fsync_file(str(entry))


def cd_export_worker(
    cd_folder: str,
    files_to_export: Sequence[str],
    normalize: bool = False,
    on_progress: ProgressFn | None = None,
    on_status: StatusFn | None = None,
    on_success: ReportFn | None = None,
    on_error: Callable[[str], None] | None = None,
    is_shutting_down_fn: StopFn | None = None,
    cancel_event: CancelToken | None = None,
    on_cancelled: Callable[[int, int], None] | None = None,
    clear_existing: bool = False,
) -> None:
    """Prepare standard CD audio in a private folder before publishing the tracks."""
    job = _Job(Path(cd_folder), None, normalize, clear_existing, cancel_event, is_shutting_down_fn, None)
    _run_export(job, files_to_export, on_progress, on_status, on_success, on_error, on_cancelled)
