"""Playlist controller managing playlist collections, reordering, and track removal with undo."""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.config import DEFAULT_PLAYLIST_NAME, atomic_save_json
from app.core.file_utils import copy_file_atomic, sanitize_filename, unused_path, write_text_atomic
from app.core.time_utils import format_time
from app.models import SongRow

logger = logging.getLogger(__name__)

LAST_GOOD_SUFFIX = ".bak"
# Folder (inside the Music folder) that "Save Song List" writes the text lists into.
SONG_LISTS_FOLDER = "Playlist Song Lists"


@dataclass(slots=True, frozen=True)
class PlaylistSnapshot:
    """Immutable copy of one revision to be written by a worker."""

    revision: int
    entries: tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(slots=True, frozen=True)
class PlaylistLoadResult:
    """What happened when the playlists file was read, so the window can tell the user."""

    unreadable: bool = False  # the file was there but could not be read
    restored_from_backup: bool = False  # the playlists come from the last copy that loaded correctly
    damaged_copy: Path | None = None  # where the unreadable file was kept for recovery

    partial: bool = False
    saving_blocked: bool = False

    @property
    def needs_notice(self) -> bool:
        return self.unreadable or self.restored_from_backup


def _same_file(a: str, b: str) -> bool:
    """Compare two song paths the way Windows does (absolute, case-insensitive)."""
    return str(Path(a).absolute()).casefold() == str(Path(b).absolute()).casefold()


def _drive_connected(path: Path) -> bool:
    """True when the drive (or network share) that ``path`` is on is connected right now."""
    anchor = path.absolute().anchor
    return not anchor or Path(anchor).exists()


def last_good_path(playlists_file: Path) -> Path:
    """Where the copy of the playlists file that last loaded correctly is kept."""
    return playlists_file.with_name(playlists_file.name + LAST_GOOD_SUFFIX)


class _MalformedPlaylists(ValueError):
    def __init__(self, recovered: dict[str, list[str]]) -> None:
        super().__init__("Some playlist entries could not be read")
        self.recovered = recovered


def _read_playlists(path: Path) -> dict[str, list[str]]:
    """Playlists stored in ``path``. Raises OSError or ValueError when the file cannot be used."""
    with path.open(encoding="utf-8") as f:
        data: object = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} does not hold a collection of playlists")
    recovered = {
        str(name): [t for t in tracks if isinstance(t, str) and t.strip() and "\x00" not in t]
        for name, tracks in data.items()
        if isinstance(name, str) and name.strip() and isinstance(tracks, list)
    }
    if not recovered or recovered != data:
        raise _MalformedPlaylists(recovered)
    return recovered


def _set_aside(path: Path) -> Path | None:
    """Move an unreadable playlists file out of the way, so the next save cannot overwrite it."""
    kept = path.with_name(f"{path.stem}.damaged-{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}")
    try:
        kept = unused_path(kept)
        path.replace(kept)
    except OSError as err:
        logger.error("Could not set the unreadable playlists file %s aside: %s", path, err)
        return None
    return kept


def _keep_as_last_good(path: Path) -> None:
    """Copy a playlists file that just loaded correctly, as the fallback for a later damaged one."""
    try:
        copy_file_atomic(path, last_good_path(path))
    except OSError as err:
        logger.warning("Could not keep a spare copy of the playlists file: %s", err)


def _spoken_length(seconds: float) -> str:
    """A length the way it is said: "45 minutes", "1 hour 5 minutes" (part minutes count as one)."""
    hours, minutes = divmod(math.ceil(seconds / 60), 60)
    minutes_text = "1 minute" if minutes == 1 else f"{minutes} minutes"
    if not hours:
        return minutes_text
    hours_text = "1 hour" if hours == 1 else f"{hours} hours"
    return f"{hours_text} {minutes_text}" if minutes else hours_text


def playlist_text(name: str, rows: Sequence[SongRow], saved_on: date) -> str:
    """The songs of a playlist as a numbered list, to read on screen or print.

    Songs whose file is gone stay in the list, marked: the list is the record of what the playlist
    holds, and a missing song is one the user may want to find again.
    """
    width = len(str(len(rows)))
    lines = [f"Playlist: {name}", f"Saved on {saved_on.day} {saved_on:%B %Y}", ""]
    for number, row in enumerate(rows, 1):
        if row.missing:
            detail = "  (song file not found)"
        elif row.seconds > 0:
            detail = f"  ({format_time(row.seconds)})"
        else:
            detail = ""
        lines.append(f"{number:>{width}}. {row.label}{detail}")
    seconds = sum(row.seconds for row in rows if not row.missing and row.seconds > 0)
    unknown = sum(1 for row in rows if row.missing or row.seconds <= 0)
    songs = "1 song" if len(rows) == 1 else f"{len(rows)} songs"
    total = songs
    if seconds:
        total += f", {_spoken_length(seconds)} in total"
        if unknown:
            total += f" (not counting {unknown} whose length is not known)"
    lines += ["", total, ""]
    return "\n".join(lines)


def save_playlist_text(folder: str | Path, name: str, text: str) -> Path:
    """Write a playlist's song list into ``folder`` as "<name>.txt" and return where it went.

    An earlier list of the same playlist is kept ("<name> (2).txt"): the user may have printed or
    written on it. Raises OSError.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    dest = unused_path(folder / f"{sanitize_filename(name)}.txt")
    write_text_atomic(dest, text)
    return dest


class PlaylistController:
    """Manages playlist state, file serialization, track reordering, and single-click removal undo.

    ``playlist_index`` always keeps pointing at the same song of the active playlist when songs are
    removed, restored, or moved, so the ▶ marker and Previous/Next stay on the song that is playing.
    """

    def __init__(self, app: object) -> None:
        self.app = app
        self._blocked_save: Path | None = None
        self._write_lock = threading.Lock()
        self._revision = 0
        self._saved_snapshot: PlaylistSnapshot | None = None
        self._saved_path: Path | None = None
        self.playlists: dict[str, list[str]] = {DEFAULT_PLAYLIST_NAME: []}
        self.active_playlist_name = DEFAULT_PLAYLIST_NAME
        self.playlist_index = 0
        self._last_removed: tuple[str, int, str] | None = None  # (playlist_name, index, track_path)
        self._last_deleted: tuple[str, int, list[str]] | None = None  # (playlist name, its place, its songs)

    def load(self, filepath: str | Path) -> PlaylistLoadResult:
        """Load playlists from the JSON file, falling back to the last copy that loaded correctly.

        Playlists cannot be made again, so an unreadable file is never left where the next save
        would overwrite it: it is moved aside under a ``.damaged-<time>`` name. A file that loads
        correctly is copied as the fallback for next time.
        """
        path = Path(filepath)
        loaded: dict[str, list[str]] | None = None
        unreadable = False
        damaged_copy: Path | None = None
        partial: dict[str, list[str]] = {}
        self._blocked_save = None
        self._saved_snapshot = None
        self._revision += 1
        if path.exists():
            try:
                loaded = _read_playlists(path)
            except (OSError, ValueError) as err:
                logger.error("The playlists file %s could not be read: %s", path, err)
                unreadable = True
                if isinstance(err, _MalformedPlaylists):
                    partial = err.recovered
                damaged_copy = _set_aside(path)
                if damaged_copy is None:
                    self._blocked_save = path.absolute()
            else:
                _keep_as_last_good(path)

        restored = False
        backup = last_good_path(path)
        if loaded is None and backup.exists():
            try:
                loaded = _read_playlists(backup)
                restored = True
            except (OSError, ValueError) as err:
                logger.error("The spare playlists file %s could not be read either: %s", backup, err)

        # The default playlist is only made when there is none at all: added to every load, it came
        # back empty at each start after the user had renamed or deleted it.
        self.playlists = loaded or partial or {DEFAULT_PLAYLIST_NAME: []}
        self.active_playlist_name = next(iter(self.playlists))
        return PlaylistLoadResult(
            unreadable=unreadable,
            restored_from_backup=restored,
            damaged_copy=damaged_copy,
            partial=bool(partial and not loaded),
            saving_blocked=self._blocked_save is not None,
        )

    def snapshot(self) -> PlaylistSnapshot:
        """Capture current edits on the UI thread without waiting for disk access."""
        self._revision += 1
        return PlaylistSnapshot(self._revision, tuple((key, tuple(tracks)) for key, tracks in self.playlists.items()))

    def save(self, filepath: str | Path, snapshot: PlaylistSnapshot | None = None) -> bool:
        """Serialize writes and discard obsolete jobs, including after a final flush."""
        path = Path(filepath)
        pending = snapshot or self.snapshot()
        with self._write_lock:
            if pending.revision != self._revision:
                return True
            if self._blocked_save == path.absolute():
                logger.warning("Preserving unreadable playlists in %s", path)
                return False
            # Shutdown can follow the worker immediately. Avoid flushing the same bytes twice.
            if (
                snapshot is None
                and self._saved_path == path.absolute()
                and self._saved_snapshot
                and pending.entries == self._saved_snapshot.entries
            ):
                return True
            try:
                atomic_save_json(path, dict(pending.entries))
            except (OSError, TypeError, ValueError) as err:
                logger.error("The playlists could not be saved to %s: %s", path, err)
                self._saved_snapshot = None
                return False
            self._saved_snapshot = pending
            self._saved_path = path.absolute()
            return True

    def create_playlist(self, name: str) -> bool:
        """Create new empty playlist."""
        if name in self.playlists:
            return False
        self.playlists[name] = []
        self.active_playlist_name = name
        return True

    def rename_playlist(self, old_name: str, new_name: str) -> bool:
        """Rename a playlist, keeping its place in the list; a song just removed can still be put back."""
        if old_name not in self.playlists or new_name in self.playlists:
            return False
        self.playlists = {new_name if name == old_name else name: tracks for name, tracks in self.playlists.items()}
        if self._last_removed and self._last_removed[0] == old_name:
            self._last_removed = (new_name, *self._last_removed[1:])
        self.active_playlist_name = new_name
        return True

    def delete_playlist(self, name: str) -> bool:
        """Delete a playlist (never the last one); ``undo_delete_playlist`` brings it back."""
        if len(self.playlists) <= 1 or name not in self.playlists:
            return False
        place = list(self.playlists).index(name)
        self._last_deleted = (name, place, self.playlists.pop(name))
        self.active_playlist_name = next(iter(self.playlists))
        self.playlist_index = 0
        return True

    def undo_delete_playlist(self) -> str | None:
        """Bring the playlist deleted last back, in its old place, and show it; returns its name.

        When a playlist with that name was made meanwhile, it comes back as "Name (2)": putting it
        back under its own name would replace the new one. None when there is nothing to bring back.
        """
        if self._last_deleted is None:
            return None
        name, place, tracks = self._last_deleted
        self._last_deleted = None
        restored, number = name, 2
        while restored in self.playlists:
            restored = f"{name} ({number})"
            number += 1
        names = list(self.playlists)
        names.insert(min(place, len(names)), restored)
        self.playlists = {entry: tracks if entry == restored else self.playlists[entry] for entry in names}
        self.active_playlist_name = restored
        self.playlist_index = 0
        return restored

    def contains(self, playlist_name: str, track_path: str) -> bool:
        """True when the playlist already has this song (same file, ignoring path case)."""
        return any(_same_file(t, track_path) for t in self.playlists.get(playlist_name, []))

    def add_track(self, playlist_name: str, track_path: str) -> bool:
        """Add track to the playlist; returns False (and adds nothing) if it is already there."""
        tracks = self.playlists.setdefault(playlist_name, [])
        if self.contains(playlist_name, track_path):
            return False
        tracks.append(track_path)
        return True

    def move_track(self, playlist_name: str, src: int, dst: int) -> int:
        """Move the track at ``src`` so it ends up at ``dst``; returns its new index."""
        tracks = self.playlists.get(playlist_name, [])
        if not (0 <= src < len(tracks)):
            return src
        dst = max(0, min(len(tracks) - 1, dst))
        if dst == src:
            return src
        tracks.insert(dst, tracks.pop(src))
        if playlist_name == self.active_playlist_name:
            if self.playlist_index == src:
                self.playlist_index = dst
            elif src < self.playlist_index <= dst:
                self.playlist_index -= 1
            elif dst <= self.playlist_index < src:
                self.playlist_index += 1
        return dst

    def move_up(self, playlist_name: str, index: int) -> int:
        """Move track at index up by 1 position."""
        tracks = self.playlists.get(playlist_name, [])
        if index <= 0 or index >= len(tracks):
            return index
        return self.move_track(playlist_name, index, index - 1)

    def move_down(self, playlist_name: str, index: int) -> int:
        """Move track at index down by 1 position."""
        tracks = self.playlists.get(playlist_name, [])
        if index < 0 or index >= len(tracks) - 1:
            return index
        return self.move_track(playlist_name, index, index + 1)

    def remove_track_with_undo(self, playlist_name: str, index: int) -> str | None:
        """Remove track from playlist and stage for undo."""
        tracks = self.playlists.get(playlist_name, [])
        if 0 <= index < len(tracks):
            removed_track = tracks.pop(index)
            self._last_removed = (playlist_name, index, removed_track)
            if playlist_name == self.active_playlist_name and index < self.playlist_index:
                self.playlist_index -= 1
            return removed_track
        return None

    def undo_remove(self) -> tuple[str, int, str] | None:
        """Restore last removed track to its original playlist index."""
        if not self._last_removed:
            return None
        pl_name, idx, track_path = self._last_removed
        self._last_removed = None
        if pl_name in self.playlists:
            tracks = self.playlists[pl_name]
            if idx <= len(tracks):
                tracks.insert(idx, track_path)
            else:
                idx = len(tracks)
                tracks.append(track_path)
            if pl_name == self.active_playlist_name and idx <= self.playlist_index:
                self.playlist_index += 1
            return pl_name, idx, track_path
        return None

    def get_next_index(self, playlist_name: str, current_index: int, repeat: bool = False) -> int | None:
        """Calculate next track index in playlist with optional loop."""
        tracks = self.playlists.get(playlist_name, [])
        if not tracks:
            return None
        if current_index + 1 < len(tracks):
            return current_index + 1
        elif repeat:
            return 0
        return None

    def get_active_tracks(self, playlist_name: str | None = None) -> list[str]:
        """Return list of track filepaths in active or specified playlist."""
        name = playlist_name or self.active_playlist_name
        return self.playlists.get(name, [])

    def get_current_track(self) -> str | None:
        """Return current track filepath in active playlist if index is valid."""
        tracks = self.get_active_tracks()
        if 0 <= self.playlist_index < len(tracks):
            return tracks[self.playlist_index]
        return None

    def get_playlist_names(self) -> list[str]:
        """Return list of all playlist names."""
        return list(self.playlists.keys())

    def get_prev_index(self, playlist_name: str, current_index: int, repeat: bool = False) -> int | None:
        """Calculate previous track index; at the first track, stay there unless repeat wraps to the end."""
        tracks = self.playlists.get(playlist_name, [])
        if not tracks:
            return None
        if current_index > 0:
            return min(current_index - 1, len(tracks) - 1)
        return len(tracks) - 1 if repeat else 0

    def relink_missing(self, library_folder: str) -> int:
        """Point playlist entries whose file is gone at a same-named file in library_folder.

        Returns the number of entries relinked (e.g. after the library folder was moved or changed).
        A song on a drive that is not connected now (a USB drive, a network folder) is left alone: it
        is only missing until the drive is back, and a song with the same name elsewhere ("01 Track
        1.wma") is usually a different song. Relinking it would be saved, and could not be undone.
        """
        library = Path(library_folder)
        if not library_folder or not library.is_dir():
            return 0
        try:
            by_name = {entry.name.casefold(): entry.name for entry in library.iterdir()}
        except OSError:
            return 0
        relinked = 0
        for tracks in self.playlists.values():
            for idx, track in enumerate(tracks):
                song = Path(track)
                if not track or song.exists() or not _drive_connected(song):
                    continue
                match = by_name.get(song.name.casefold())
                if match:
                    # Spelled like the Library rows (``_library_row_path``), which are compared as text.
                    tracks[idx] = os.path.join(library_folder, match)
                    relinked += 1
        return relinked
