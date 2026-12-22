"""Library controller handling scanning, renaming, file import, and safe deletion with undo."""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from app.config import AUDIO_EXTS
from app.core.file_utils import copy_file_atomic, remove_work_file, replace_with_retry, unused_path
from app.core.task_manager import task_mgr
from app.services.clipper import discard_orphan_backup, find_orphan_backups, original_backup_path

try:
    from send2trash import send2trash as _send2trash
except ImportError:
    _send2trash = None

logger = logging.getLogger(__name__)

UNDO_DIR_NAME = ".undo_trash"
# Temporary files this app makes in the Library folder while it copies, clips or restores a song. Each
# name carries the id of the process that made it, so no file of the user's can match.
_WORK_FILE_RE = re.compile(
    r"^(?:\.clip_tmp_(?P<clip_pid>\d+)_\d+\.(?:mp3|wav)"
    r"|(?P<song>.+)\.(?P<pid>\d+)\.(?P<kind>partial|incoming|restoring))$"
)
# A complete copy of a song that was about to be renamed into place ("Song.mp3.<pid>.restoring").
_READY_COPY_KINDS = ("incoming", "restoring")


@dataclass(slots=True, frozen=True)
class ImportResult:
    """What an import did, by file name, so the window can report it truthfully."""

    copied: tuple[str, ...] = ()  # songs now in the Library (under these names)
    renamed: tuple[str, ...] = ()  # the copied songs that were given a new name to avoid a clash
    failed: tuple[str, ...] = ()  # songs that could not be copied
    replaced: tuple[str, ...] = ()  # the copied songs that replaced one already there (now in the Recycle Bin)


@dataclass(slots=True, frozen=True)
class UndoResult:
    """What Undo brought back, by file name; false when nothing came back."""

    restored: tuple[str, ...] = ()  # songs back in the Library (under these names)
    renamed: tuple[str, ...] = ()  # the restored songs that got a new name because theirs was taken meanwhile

    def __bool__(self) -> bool:
        return bool(self.restored)


def _path_key(path: Path) -> str:
    """A path as Windows compares it (absolute, case-insensitive)."""
    return str(path.absolute()).casefold()


def _free_name(dest: Path, taken_names: set[str]) -> Path:
    """``dest`` renamed to the first "Name (2).ext"-style name that neither exists nor is planned."""
    number = 2
    while True:
        candidate = dest.with_name(f"{dest.stem} ({number}){dest.suffix}")
        if candidate.name.casefold() not in taken_names and not candidate.exists():
            return candidate
        number += 1


def _finish_interrupted_swap(ready: Path, song: Path) -> bool:
    """Put the complete copy ``ready`` in place of ``song``, which an earlier run had already moved away.

    Restoring an original and replacing a song on import both send the old song to the Recycle Bin
    and then rename a finished copy into its place. A run that ended between the two steps left
    the Library without the song; removing the copy as well (and then its backup, as an orphan)
    would leave it with neither version. True when the song is back; raises OSError.
    """
    if song.exists():
        return False
    # The backup belongs to the song that is gone: left in place, it would pass for the original of
    # the one put back here.
    discard_orphan_backup(song)
    replace_with_retry(ready, song)
    return True


def remove_stale_work_files(folder: Path) -> int:
    """Tidy the app's own temporary files that an earlier run left in ``folder``.

    A run that was ended mid-save (a crash, the power going) leaves its half-made copy or clip
    behind; a leftover clip even shows up in the Library as a song. They are removed, except for a
    complete copy whose song is gone: that one takes the song's place (``_finish_interrupted_swap``).
    Files of this run are kept: one of them may be in use right now. Returns the number of files
    handled.
    """
    try:
        entries = list(folder.iterdir())
    except OSError:
        return 0
    handled = 0
    for entry in entries:
        match = _WORK_FILE_RE.match(entry.name)
        if match is None or int(match.group("clip_pid") or match.group("pid")) == os.getpid():
            continue
        try:
            if not entry.is_file():
                continue
            if match.group("kind") in _READY_COPY_KINDS and _finish_interrupted_swap(
                entry, folder / match.group("song")
            ):
                logger.info("Put %s back in the Library after an interrupted save", match.group("song"))
            else:
                remove_work_file(entry)  # earlier versions left read-only copies of songs from a CD
            handled += 1
        except OSError as err:
            logger.warning("Could not tidy the leftover file %s: %s", entry.name, err)
    return handled


def _hide_path(path: str) -> None:
    """Mark a folder hidden on Windows so the undo area does not clutter File Explorer."""
    if os.name == "nt":
        with contextlib.suppress(Exception):
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)  # FILE_ATTRIBUTE_HIDDEN


def _trash_staged_file(staging_path: str | Path, orig_path: str | Path | None) -> bool:
    """Recycle a staged file, preserving it for recovery if recycling is unavailable."""
    staged = Path(staging_path)
    if not staged.exists():
        return False
    if _send2trash is None:
        logger.warning("Recycle Bin unavailable. Keeping %s in the undo folder.", staged)
        return False
    target = staged
    if orig_path and not Path(orig_path).exists():
        try:
            target = staged.rename(orig_path)
        except OSError as err:
            logger.warning("Could not restore %s before recycling: %s", staged, err)
    try:
        _send2trash(str(target))
    except OSError as err:
        logger.warning("Could not recycle %s: %s", target, err)
        return False
    with contextlib.suppress(OSError):
        staged.parent.rmdir()
    return True


# One staged delete: (original path, staging path, file name, [(playlist name, [positions])]).
PendingDelete = tuple[str, str, str, list[tuple[str, list[int]]]]


def _trash_pending(pending: Sequence[PendingDelete]) -> tuple[str, ...]:
    """Send staged deletes (and the trim backups staged with them) to the Recycle Bin.

    Returns the songs that Windows would not recycle and that are therefore back in the Library.
    """
    kept: list[str] = []
    for orig_path, staging_path, name, _playlists in pending:
        song = Path(orig_path)
        name_taken = song.exists()  # by a newer song: that one is not the deleted song coming back
        _trash_staged_file(original_backup_path(staging_path), original_backup_path(orig_path))
        if not _trash_staged_file(staging_path, orig_path) and not name_taken and song.exists():
            kept.append(name)
    return tuple(kept)


def _replace_song(src: Path, dest: Path) -> None:
    """Put ``src`` in place of the Library song ``dest``; the old song goes to the Recycle Bin.

    The new copy is complete before the old song is touched, so a failed copy leaves it as it was.
    A backup kept from trimming the old song belongs to the old song: it is recycled too, or else
    'Restore Original' would put the old song back over the new one. Raises OSError when the new
    song could not be put in place; the old song is then still in the Library or the Recycle Bin.
    """
    if _send2trash is None:
        raise OSError("the Recycle Bin cannot be used, so the old song was left in place")
    # Not an audio file name, so the Library list never shows the copy while it is being made.
    incoming = dest.with_name(f"{dest.name}.{os.getpid()}.incoming")
    try:
        copy_file_atomic(src, incoming)
        _send2trash(str(dest))
        replace_with_retry(incoming, dest)
    finally:
        with contextlib.suppress(FileNotFoundError):
            incoming.unlink()

    old_backup = Path(original_backup_path(str(dest)))
    if not old_backup.exists():
        return
    try:
        _send2trash(str(old_backup))
        return
    except OSError as err:
        logger.warning("Could not recycle %s: %s", old_backup.name, err)
    # Renamed so it can no longer be "restored" over the new song; the old original stays on disk.
    kept = old_backup.with_name(f"{old_backup.name}.replaced-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        replace_with_retry(old_backup, kept)
    except OSError as err:
        # The new song is in place, so the import itself succeeded and is reported as such.
        logger.error("Could not set the old backup %s aside: %s", old_backup.name, err)


class LibraryController:
    """Manages audio files in the music library, renaming, and safe deletion with undo."""

    def __init__(self, app: object) -> None:
        self.app = app
        self._pending_deletes: list[PendingDelete] = []
        # Called (on a worker thread) with the names of deleted songs that are back in the Library
        # because the Recycle Bin did not take them.
        self.on_not_recycled: Callable[[tuple[str, ...]], None] | None = None

    def scan_files(self, folder: str | Path) -> list[str]:
        """The audio file names in ``folder``, sorted; empty when the folder cannot be read.

        A folder that is missing is left missing. Creating it here put an empty folder where the
        songs should be, and the window then said "Your Library is empty" instead of saying that
        the music folder cannot be found.

        The app's own unfinished files are left out: a clip is cut under a temporary ``.mp3`` name
        in this folder, and it would otherwise show as a song until the save has finished.
        """
        library = Path(folder)
        if not str(folder):
            return []
        try:
            names = [entry.name for entry in library.iterdir()]
        except OSError as err:
            logger.warning("The Library folder %s could not be read: %s", library, err)
            return []
        songs = [name for name in names if name.lower().endswith(AUDIO_EXTS) and not _WORK_FILE_RE.match(name)]
        return sorted(songs, key=str.lower)

    @staticmethod
    def build_import_plan(
        paths: Sequence[str | Path], library_folder: str | Path
    ) -> tuple[list[tuple[str, str]], list[str]]:
        """Plan the copies for dropped or selected files/folders.

        Returns the ``(source, destination)`` pairs and the names that are already in the Library.
        Two different files with the same name are both imported: the later one gets a free
        "Name (2).mp3"-style name instead of overwriting the first.
        """
        library = Path(library_folder)
        sources: list[Path] = []
        for raw in paths:
            path = Path(raw)
            if path.is_file() and path.suffix.lower() in AUDIO_EXTS:
                sources.append(path)
            elif path.is_dir():
                sources.extend(f for f in sorted(path.rglob("*")) if f.is_file() and f.suffix.lower() in AUDIO_EXTS)

        planned: list[tuple[str, str]] = []
        dest_exists: list[str] = []
        seen_sources: set[str] = set()
        taken_names: set[str] = set()
        for src in sources:
            src_key = _path_key(src)
            if src_key in seen_sources:  # the same file dropped twice (a folder and a file inside it)
                continue
            seen_sources.add(src_key)
            dest = library / src.name
            if _path_key(dest) == src_key:  # already in the Library folder
                continue
            if dest.name.casefold() in taken_names:
                dest = _free_name(dest, taken_names)
            taken_names.add(dest.name.casefold())
            planned.append((str(src), str(dest)))
            if dest.exists():
                dest_exists.append(dest.name)
        return planned, dest_exists

    def rename_file(self, old_path: str, new_name: str, playlists: dict[str, list[str]]) -> str:
        """Rename a song on disk and in every playlist; returns its new path. Raises OSError."""
        old = Path(old_path)
        # Same folder spelling as before (these paths are compared as text); only the name changes.
        new_path = old_path[: len(old_path) - len(old.name)] + new_name
        new = Path(new_path)
        old_key = _path_key(old)
        if new.exists() and _path_key(new) != old_key:
            raise FileExistsError(f"A file named '{new_name}' already exists.")

        discard_orphan_backup(new)
        old_backup = Path(original_backup_path(old_path))
        new_backup = Path(original_backup_path(new_path))
        # Move the backup first. A locked original must leave the playable song in place.
        moving_backup = old_backup.is_file() and old_key != _path_key(new)
        if moving_backup:
            old_backup.rename(new_backup)
        try:
            os.replace(old, new)
        except OSError as err:
            if moving_backup:
                try:
                    new_backup.rename(old_backup)
                except OSError as rollback:
                    logger.error("Original retained at %s after rollback failed: %s", new_backup, rollback)
                    raise OSError("The original song could not be put back") from err
            raise
        for tracks in playlists.values():
            for idx, track in enumerate(tracks):
                if _path_key(Path(track)) == old_key:
                    tracks[idx] = new_path
        return new_path

    def stage_delete_with_undo(self, filepath: str, playlists: dict[str, list[str]]) -> str:
        """Stage one file for deletion (see ``stage_delete_many``); returns its file name."""
        if _send2trash is None:
            raise OSError("The Recycle Bin is unavailable")
        self.flush_pending_trash()
        return self._stage_one_delete(filepath, playlists)

    def stage_delete_many(
        self, filepaths: list[str], playlists: dict[str, list[str]], same_batch: bool = False
    ) -> tuple[list[str], list[tuple[str, OSError]]]:
        """Stage several files for deletion as one undoable batch.

        Returns the staged file names and ``(file name, error)`` for files that could not be moved
        (for example because another program has them open); those stay in the Library untouched.
        ``same_batch`` adds the files to the batch staged last, so that one Undo brings back both.
        """
        if _send2trash is None:
            raise OSError("The Recycle Bin is unavailable")
        if not same_batch:
            self.flush_pending_trash(background=True)
        staged: list[str] = []
        failed: list[tuple[str, OSError]] = []
        for filepath in filepaths:
            try:
                staged.append(self._stage_one_delete(filepath, playlists))
            except OSError as e:
                logger.warning("Could not stage %s: %s", filepath, e)
                failed.append((Path(filepath).name, e))
        return staged, failed

    def _stage_one_delete(self, filepath: str, playlists: dict[str, list[str]]) -> str:
        """Move a file into a hidden undo area and take it out of the playlists (restorable by undo).

        The file keeps its real name inside a unique sub-folder, and is moved back to its original
        location before going to the Recycle Bin, so a later 'Restore' from the Bin works normally.
        """
        song = Path(filepath)
        undo_root = song.parent / UNDO_DIR_NAME
        staging_dir = undo_root / uuid.uuid4().hex
        staging_dir.mkdir(parents=True)
        _hide_path(str(undo_root))
        staged = staging_dir / song.name

        # Move first: if the file is locked, playlists must stay as they were. A rename, never a
        # copy: copying a song that is in use left a second, full-size copy in the undo folder.
        try:
            song.rename(staged)
        except OSError:
            with contextlib.suppress(OSError):
                staging_dir.rmdir()
            raise

        # The untrimmed backup of a trimmed song goes (and comes back on Undo) with it.
        backup = Path(original_backup_path(filepath))
        if backup.is_file():
            try:
                backup.rename(original_backup_path(str(staged)))
            except OSError as err:
                logger.warning("The backup of %s could not be staged with it: %s", song.name, err)

        # Remember playlists where this track was present
        target = _path_key(song)
        affected_playlists = []
        for pl_name, tracks in playlists.items():
            indices = [i for i, track in enumerate(tracks) if _path_key(Path(track)) == target]
            if indices:
                affected_playlists.append((pl_name, indices))
                playlists[pl_name] = [track for track in tracks if _path_key(Path(track)) != target]

        self._pending_deletes.append((filepath, str(staged), song.name, affected_playlists))
        return song.name

    def playlist_renamed(self, old_name: str, new_name: str) -> None:
        """Let Undo put deleted songs back into a playlist that has a new name since."""
        self._pending_deletes = [
            (path, staged, name, [(new_name if pl == old_name else pl, places) for pl, places in affected])
            for path, staged, name, affected in self._pending_deletes
        ]

    def undo_delete(self, playlists: dict[str, list[str]]) -> UndoResult:
        """Put the staged deleted file(s) back in the Library and the playlists.

        A song whose name was taken meanwhile (a download with the same title) comes back as
        "Name (2).mp3": moving it onto the new song would replace that one. A song that could not be
        moved back stays staged, so Undo can be tried again.
        """
        pending, self._pending_deletes = self._pending_deletes, []
        restored: list[str] = []
        renamed: list[str] = []
        still_staged = []
        # Newest first, so playlist positions are restored in the reverse order they were removed.
        for entry in reversed(pending):
            orig_path, staging_path, _filename, affected_playlists = entry
            staged = Path(staging_path)
            target = orig_path
            try:
                if staged.exists():
                    free = unused_path(orig_path)
                    if free.name != Path(orig_path).name:
                        # Same folder spelling as before; only the file name changes.
                        target = orig_path[: len(orig_path) - len(Path(orig_path).name)] + free.name
                        renamed.append(free.name)
                    discard_orphan_backup(target)
                    replace_with_retry(staged, target)
                    staged_backup = Path(original_backup_path(staging_path))
                    if staged_backup.exists():
                        replace_with_retry(staged_backup, original_backup_path(target))
                    with contextlib.suppress(OSError):
                        staged.parent.rmdir()
            except OSError as err:
                logger.error("Undo could not put %s back: %s", Path(orig_path).name, err)
                still_staged.append(entry)
                continue
            for pl_name, indices in affected_playlists:
                if pl_name in playlists:
                    for idx in indices:
                        if idx <= len(playlists[pl_name]):
                            playlists[pl_name].insert(idx, target)
                        else:
                            playlists[pl_name].append(target)
            restored.append(Path(target).name)
        self._pending_deletes = list(reversed(still_staged))
        return UndoResult(tuple(restored), tuple(renamed))

    def flush_pending_trash(self, background: bool = False) -> None:
        """Commit pending staged deletes to the Windows Recycle Bin.

        ``background`` does the moving on a worker, for calls from the window's thread: the Recycle
        Bin can take seconds for a big file or a slow drive. Without it (closing, restarting) the
        files are in the Recycle Bin when this returns. ``on_not_recycled`` hears of the songs that
        could not be moved there.
        """
        pending, self._pending_deletes = self._pending_deletes, []
        if not pending:
            return

        def _recycle() -> None:
            kept = _trash_pending(pending)
            if kept and self.on_not_recycled is not None:
                self.on_not_recycled(kept)

        if not background or task_mgr.submit_task(_recycle) is None:
            _recycle()

    @staticmethod
    def recover_stranded_deletes(folder: str | Path | None) -> int:
        """Tidy the Library folder after a crash or forced exit; returns the number of files handled.

        Files left in the undo area go to the Recycle Bin (legacy '<name>.undo' files too), the
        app's own unfinished temporary files are removed (``remove_stale_work_files``), and trim
        backups whose song is gone are set aside (``discard_orphan_backup``).
        """
        if not folder:
            return 0
        library = Path(folder)
        handled = remove_stale_work_files(library)
        for song in find_orphan_backups(library):
            try:
                handled += discard_orphan_backup(song)
            except OSError as err:
                logger.warning("Could not set the leftover backup of %s aside: %s", song.name, err)
        undo_root = library / UNDO_DIR_NAME
        if not undo_root.is_dir():
            return handled
        # os.walk, not Path.walk: that one needs Python 3.12.
        for root_dir, _dirs, files in os.walk(undo_root, topdown=False):
            for name in files:
                original_name = name[: -len(".undo")] if name.endswith(".undo") else name
                if _trash_staged_file(Path(root_dir) / name, library / original_name):
                    handled += 1
            with contextlib.suppress(OSError):
                Path(root_dir).rmdir()
        return handled

    def import_external_files(
        self,
        planned_copies: Sequence[tuple[str, str]],
        is_shutting_down_fn: Callable[[], bool] | None,
        on_done: Callable[[ImportResult], None] | None,
    ) -> None:
        """Copy external files into the Library folder on a worker thread and report what happened.

        Each file is copied under a temporary name and renamed when complete, so a source that
        vanishes halfway never leaves a cut-off song (or damages one that was being replaced).
        A Library folder that was deleted is made again, as a download does.
        A song that is already in the Library is replaced only after the old one is in the
        Recycle Bin, where the user can get it back.
        """

        def _worker() -> None:
            copied: list[str] = []
            renamed: list[str] = []
            failed: list[str] = []
            replaced: list[str] = []
            for src, dest in planned_copies:
                if is_shutting_down_fn and is_shutting_down_fn():
                    break
                src_path, dest_path = Path(src), Path(dest)
                replacing = dest_path.exists()
                try:
                    if replacing:
                        _replace_song(src_path, dest_path)
                    else:
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        discard_orphan_backup(dest_path)
                        copy_file_atomic(src_path, dest_path)
                except OSError as err:
                    logger.error("Import of %s failed: %s", src_path, err)
                    failed.append(src_path.name)
                    continue
                copied.append(dest_path.name)
                if dest_path.name != src_path.name:
                    renamed.append(dest_path.name)
                if replacing:
                    replaced.append(dest_path.name)
            if on_done:
                on_done(ImportResult(tuple(copied), tuple(renamed), tuple(failed), tuple(replaced)))

        task_mgr.submit_task(_worker)
