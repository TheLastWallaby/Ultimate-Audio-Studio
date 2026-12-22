"""Audio clipping, volume boosting, fading, and audition slice generation."""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from app.config import PREVIEW_CACHE_DIR, ffmpeg_path, log_error, run_ffmpeg
from app.core.file_utils import copy_file_atomic, fsync_file
from app.core.file_utils import replace_with_retry as _replace_with_retry
from app.core.process_utils import ffmpeg_timed_out
from app.platform_utils import has_recycle_bin
from app.services.ffmpeg_args import MP3_VBR_QUALITY, clip_filter_chain, mp3_audio_only_args, mp3_output_args

try:
    from send2trash import send2trash as _send2trash
except ImportError:  # pragma: no cover - send2trash is a hard dependency; kept for source runs without it
    _send2trash = None

__all__ = [
    "MP3_VBR_QUALITY",
    "ORIGINAL_BACKUP_SUFFIX",
    "clip_audio_worker",
    "create_audition_slice",
    "discard_orphan_backup",
    "find_orphan_backups",
    "has_original_backup",
    "original_backup_path",
    "restore_original",
]

logger = logging.getLogger(__name__)

ORIGINAL_BACKUP_SUFFIX = ".original.bak"
_CLIP_TIMEOUT_MIN_SEC = 120.0
_CLIP_TIMEOUT_MAX_SEC = 1800.0


def original_backup_path(song_path: str) -> str:
    """Where the untrimmed song is kept after a clip was saved over it."""
    return song_path + ORIGINAL_BACKUP_SUFFIX


def has_original_backup(song_path: str | None) -> bool:
    """True when a clip replaced this song and its original can still be restored."""
    return bool(song_path) and os.path.isfile(original_backup_path(str(song_path)))


def discard_orphan_backup(song: str | Path) -> bool:
    """Set aside a backup that is left under ``song``'s name although that song is gone; True when one was.

    Call this before a new song takes the name. The backup belongs to a song that was deleted
    outside the app. Left in place it would pass for the new song's original: 'Restore Original
    Song' would put the old recording over the new song, and a clip saved over the new song would
    find "a backup" and keep none of the new song. The backup goes to the Recycle Bin; on a drive
    without one it is only renamed, so nothing is deleted for good. Raises OSError when it could
    not be moved out of the way.
    """
    song = Path(song)
    backup = Path(original_backup_path(str(song)))
    if song.exists() or not backup.is_file():
        return False
    if _send2trash is not None and has_recycle_bin(backup):
        try:
            _send2trash(str(backup))
            return True
        except OSError as err:
            logger.warning("Could not recycle the leftover backup %s: %s", backup.name, err)
    kept = backup.with_name(f"{backup.name}.orphaned-{time.strftime('%Y%m%d-%H%M%S')}")
    _replace_with_retry(backup, kept)
    return True


def find_orphan_backups(folder: Path) -> list[Path]:
    """The songs in ``folder`` that are gone while their trim backup is still there."""
    try:
        names = [entry.name for entry in folder.iterdir() if entry.name.endswith(ORIGINAL_BACKUP_SUFFIX)]
    except OSError:
        return []
    songs = [folder / name[: -len(ORIGINAL_BACKUP_SUFFIX)] for name in sorted(names)]
    return [song for song in songs if not song.exists()]


def _ensure_original_backup(song: Path) -> Path:
    """Keep a complete copy of the untrimmed song before a clip replaces it; returns the backup.

    The first original is kept across re-trims, and an interrupted copy is never mistaken for a
    backup (``copy_file_atomic``). Raises OSError when no complete backup exists afterwards; the
    caller must then leave the song untouched.
    """
    backup = Path(original_backup_path(str(song)))
    if backup.is_file() and backup.stat().st_size > 0:
        return backup
    try:
        copy_file_atomic(song, backup)
    except OSError as err:
        raise OSError(f"The original song could not be backed up, so it was left unchanged ({err})") from err
    return backup


def _recycle(song: Path) -> None:
    """Move ``song`` to the Recycle Bin, trying again while something still has it open; raises OSError.

    The app's own FFmpeg lets go of a song a moment after it was told to stop.
    """
    if _send2trash is None:
        return
    for attempt in range(5):
        try:
            _send2trash(str(song))
            return
        except OSError as err:
            logger.info("%s cannot be moved to the Recycle Bin yet: %s", song.name, err)
            time.sleep(0.08 * (attempt + 1))
    _send2trash(str(song))


def restore_original(song_path: str | Path) -> None:
    """Put the untrimmed original back in place of the trimmed song.

    The trimmed version goes to the Recycle Bin (under its own name, so it can be recovered).
    A complete copy of the original is made ready first, so a backup that cannot be read (held by
    an antivirus scan, a failing drive) is found out while the trimmed song is still in the Library.
    Raises OSError when the backup is missing or a file is locked.
    """
    song = Path(song_path)
    backup = Path(original_backup_path(str(song)))
    if not backup.is_file():
        raise FileNotFoundError(f"No original backup found for {song.name}")
    # Not an audio file name, so the Library list never shows it.
    ready = song.with_name(f"{song.name}.{os.getpid()}.restoring")
    try:
        copy_file_atomic(backup, ready)
        if song.exists():
            _recycle(song)
        _replace_with_retry(ready, song)
    finally:
        with contextlib.suppress(OSError):  # gone after a successful swap; the backup still holds the original
            ready.unlink()
    try:
        backup.unlink()
    except OSError as err:
        # The song is restored; a leftover backup only keeps the 'Restore Original Song' button showing.
        logger.warning("Could not remove the used backup %s: %s", backup.name, err)


def create_audition_slice(
    filepath: str,
    s_time: float,
    e_time: float,
    gain_db: float = 0.0,
    soften: bool = False,
    fade_sec: float = 1.5,
) -> str | None:
    """Generate a temporary rendered preview slice with volume boost and fade applied for 'Test Clip'."""
    if not filepath or not os.path.exists(filepath) or not os.path.exists(ffmpeg_path):
        return None
    try:
        os.makedirs(PREVIEW_CACHE_DIR, exist_ok=True)
        clip_dur = max(0.05, e_time - s_time)
        slice_file = os.path.join(PREVIEW_CACHE_DIR, f"audition_{os.getpid()}_{int(time.time() * 1000)}.wav")
        args = [
            "-y",
            "-accurate_seek",
            "-ss",
            f"{s_time:.3f}",
            "-i",
            filepath,
            "-t",
            f"{clip_dur:.3f}",
            "-af",
            clip_filter_chain(clip_dur, gain_db, soften, fade_sec),
            "-ar",
            "44100",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            slice_file,
        ]
        res = run_ffmpeg(args, timeout=10)
        if res.returncode == 0 and os.path.exists(slice_file) and os.path.getsize(slice_file) > 0:
            return slice_file
    except Exception as ex:
        log_error(f"create_audition_slice failed: {ex}")
    return None


# How an MP3 clip carries the song's cover picture: copied, re-encoded (PNG art), or left out.
ClipCover = Literal["copy", "mjpeg", "none"]


def _clip_args(
    filepath: str, s_time: float, dur: float, audio_filter: str, wav: bool, cover: ClipCover, title: str | None = None
) -> list[str]:
    """FFmpeg arguments (without the output file) that cut one clip out of ``filepath``.

    ``title`` replaces the song's title tag; without it the clip keeps the song's title.
    """
    # The Library list shows the title tag: a clip saved under a new name would otherwise be listed
    # under the full song's title, and look like a second copy of it.
    retitle = ["-metadata", f"title={title}"] if title else []
    if wav:
        args = ["-y", "-accurate_seek", "-ss", f"{s_time:.3f}", "-i", filepath, "-t", f"{dur:.3f}"]
        return args + ["-af", audio_filter, "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le"] + retitle
    # No seek before "-i", so the cover picture (stream 0:v, at the very start) is kept. The cut is
    # made inside the filter, ahead of the fades: with "-ss" after "-i" the fades ran on the full
    # song's clock, and a clip starting later than its own length had faded out before it began, so
    # it was saved as silence.
    trimmed = f"asetpts=PTS-STARTPTS,atrim=start={s_time:.3f}:duration={dur:.3f},{audio_filter}"
    args = ["-y", "-i", filepath, "-af", trimmed]
    if cover == "none":
        return args + mp3_audio_only_args(filepath) + retitle
    return args + mp3_output_args(filepath, cover) + retitle


def _has_content(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _clip_timeout_sec(clip_end_sec: float) -> int:
    """Seconds FFmpeg may take to cut a clip that ends ``clip_end_sec`` into the song.

    The MP3 path decodes the song from its start up to the end of the clip. Even a slow PC does that
    several times faster than the music plays, so "as long as it would take to listen to it, plus a
    minute" never stops a healthy run, however long the clip is.
    """
    return int(min(_CLIP_TIMEOUT_MAX_SEC, max(_CLIP_TIMEOUT_MIN_SEC, 60.0 + clip_end_sec)))


def clip_audio_worker(
    filepath: str | Path,
    s_time: float,
    e_time: float,
    save_name: str | Path,
    soften: bool = False,
    gain_db: float = 0.0,
    is_self_overwrite: bool = False,
    on_success: Callable[[str, str, bool], None] | None = None,
    on_error: Callable[[str], None] | None = None,
    fade_sec: float = 1.5,
    title: str | None = None,
) -> None:
    """Export sample-accurate clipped audio file with backup protection and Windows lock retries.

    When the clip replaces the song it was cut from, the song is only replaced once a complete
    backup of the original exists; otherwise the save fails and the song is left as it was.
    ``title`` is stored as the clip's title tag (for a clip saved as a new song).
    """
    source = str(filepath)
    target = Path(save_name)
    save_dir = target.absolute().parent
    wav = target.suffix.lower() == ".wav"
    tmp_ext = ".wav" if wav else ".mp3"
    tmp_save = save_dir / f".clip_tmp_{os.getpid()}_{int(time.time() * 1000)}{tmp_ext}"
    # A backup made by this save is taken away again when the save fails: the song is then still the
    # original, and a leftover backup would offer 'Restore Original Song' for a song that was never trimmed.
    made_backup: Path | None = None
    replaced = False

    try:
        # Inside the guard: on a drive that has gone, this fails, and the window must hear of it.
        save_dir.mkdir(parents=True, exist_ok=True)
        dur = max(0.01, e_time - s_time)
        audio_filter = clip_filter_chain(dur, gain_db, soften, fade_sec)
        timeout = _clip_timeout_sec(e_time)

        # An MP3 is tried with its cover picture copied, then re-encoded (PNG art cannot be copied
        # into an MP3), then without it. Every try runs through run_ffmpeg, so each has a time limit.
        covers: tuple[ClipCover, ...] = ("none",) if wav else ("copy", "mjpeg", "none")
        for cover in covers:
            with contextlib.suppress(OSError):
                tmp_save.unlink()
            result = run_ffmpeg(
                _clip_args(source, s_time, dur, audio_filter, wav, cover, title) + [str(tmp_save)], timeout=timeout
            )
            if result.returncode == 0 and _has_content(tmp_save):
                break
            if ffmpeg_timed_out(result):
                raise RuntimeError(str(result.stderr))  # another try would only time out again
        else:
            raise RuntimeError(f"FFmpeg could not clip {Path(source).name}: {str(result.stderr)[-300:]}")

        if is_self_overwrite:
            time.sleep(0.05)
            # The original is the one thing that cannot be made again: no complete backup, no replace.
            had_backup = has_original_backup(str(target))
            backup = _ensure_original_backup(target)
            made_backup = None if had_backup else backup
        else:
            discard_orphan_backup(target)

        # On disk before the swap: a power cut must not leave an empty song where the clip should be.
        fsync_file(tmp_save)
        # Resilient file replace against Windows file indexing / antivirus locks
        _replace_with_retry(str(tmp_save), str(target))
        replaced = True

        if on_success:
            on_success(target.name, str(save_name), is_self_overwrite)
    except Exception as e:  # last-resort guard: a worker must always report back to the window
        with contextlib.suppress(OSError):
            tmp_save.unlink()
        if made_backup is not None and not replaced:
            with contextlib.suppress(OSError):
                made_backup.unlink()
        logger.error("clip_audio_worker: %s", e)
        if on_error:
            on_error(str(e))
