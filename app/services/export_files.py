"""Track ownership of verified exports and publish completed files without overwriting songs."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from app.core.file_utils import atomic_save_json, remove_work_file

logger = logging.getLogger(__name__)
MANIFEST = "00_UAS_export.json"
_OUTPUT = re.compile(r"(?:[0-9]{2,} - .+\.(?:mp3|wav)|00_.+\.m3u8?)", re.I)
# While an export replaces an earlier one, the earlier files wait in a folder of this name, together
# with the record of the new export. If the drive is pulled out meanwhile, the next export to it
# either finishes the exchange or undoes it (``_settle``).
_HOLD_PREFIX = ".uas-old-"
_JOURNAL = "journal.json"
_JOURNAL_FILE = re.compile(r"journal\.json(?:\..+\.tmp)?")


@dataclass(frozen=True, slots=True)
class _Record:
    """What an export wrote: each file's name and SHA-256, and an id that tells two exports apart."""

    files: dict[str, str]
    export_id: str = ""


@dataclass(frozen=True, slots=True)
class OwnFile:
    """A file of an earlier export, checked to be exactly as this app wrote it."""

    path: Path
    size: int
    modified_ns: int

    def move_into(self, folder: Path) -> None:
        """Move the file to ``folder``; raises OSError when it changed since it was checked."""
        now = self.path.stat()
        if (now.st_size, now.st_mtime_ns) != (self.size, self.modified_ns):
            raise OSError(f"{self.path.name} has changed")
        _move(self.path, folder / self.path.name)


@dataclass(frozen=True, slots=True)
class EarlierExport:
    """The earlier export in a folder: files that may be replaced (by lower-case name), and what stays."""

    own: Mapping[str, OwnFile] = field(default_factory=dict)
    kept: tuple[str, ...] = ()  # a plain sentence for every file that must stay


NO_EARLIER_EXPORT = EarlierExport()


def _digest(path: Path, stopping: Callable[[], bool]) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            if stopping():
                raise InterruptedError("Export stopped")
            digest.update(block)
    return digest.hexdigest()


def _is_link(path: Path) -> bool:
    """True for a symbolic link or a Windows junction, which can lead to files somewhere else."""
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(info.st_mode) or bool(reparse)


def _read_record(path: Path) -> _Record:
    """Read an export record; empty when there is none. Raises ValueError for anything unexpected."""
    if path.is_symlink():
        raise ValueError("Unexpected export record")
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _Record({})
    if not isinstance(data, dict) or data.get("format") != "UAS-1":
        raise ValueError("Unrecognized export record")
    entries: object = data.get("files")
    if not isinstance(entries, dict):
        raise ValueError("Missing export records")
    result: dict[str, str] = {}
    for name, digest in entries.items():
        if not isinstance(name, str) or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid export record")
        result[name] = digest
    export_id: object = data.get("id")
    return _Record(result, export_id if isinstance(export_id, str) else "")


def _listed(folder: Path, records: Mapping[str, str]) -> list[Path]:
    # Never construct a deletion path from text supplied by a removable drive.
    return (
        sorted(
            path
            for path in folder.iterdir()
            if path.name in records and _OUTPUT.fullmatch(path.name) and not path.is_symlink() and path.is_file()
        )
        if records
        else []
    )


def find_previous_export(folder: str | Path) -> list[str]:
    """List recorded candidates. The worker verifies contents before removal."""
    root = Path(folder)
    try:
        return [str(path) for path in _listed(root, _read_record(root / MANIFEST).files)]
    except (ValueError, OSError) as err:
        logger.warning("Could not inspect prior export in %s: %s", root, err)
        return []


def read_earlier_export(folder: Path, sources: Sequence[str], stopping: Callable[[], bool]) -> EarlierExport:
    """Check every file of the earlier export in ``folder``: only unchanged ones may be replaced.

    A file that is one of the ``sources`` of the new export stays too, and so does one that another
    program holds open: Windows would refuse to move it in the middle of the exchange.
    """
    records = _read_record(folder / MANIFEST).files
    protected = {str(Path(name).absolute()).casefold() for name in sources}
    own: dict[str, OwnFile] = {}
    kept: list[str] = []
    for path in _listed(folder, records):
        if str(path.absolute()).casefold() in protected:
            kept.append(f"{path.name} was kept because it is a source song.")
            continue
        try:
            info = path.stat()
            if _digest(path, stopping) != records[path.name]:
                kept.append(f"{path.name} changed and was kept.")
                continue
            path.rename(path)  # refused while the file is open elsewhere; otherwise changes nothing
            own[path.name.casefold()] = OwnFile(path, info.st_size, info.st_mtime_ns)
        except InterruptedError:
            raise
        except OSError as err:
            logger.warning("Keeping %s: %s", path, err)
            kept.append(f"{path.name} could not be removed. Check the folder before playing it.")
    return EarlierExport(own, tuple(kept))


def export_name(folder: Path, name: str, earlier: EarlierExport) -> str:
    """``name``, or the first "Name (2).ext" that is free in ``folder`` or belongs to the earlier export.

    Replacing an export therefore gives the same names again, which car stereos and playlists on the
    drive remember, instead of switching between "Song" and "Song (2)".
    """
    wanted = Path(name)
    candidate, number = name, 2
    while candidate.casefold() not in earlier.own and (folder / candidate).exists():
        candidate = f"{wanted.stem} ({number}){wanted.suffix}"
        number += 1
    return candidate


def _move(source: Path, target: Path) -> None:
    # Windows rename refuses collisions. POSIX rename silently replaces them.
    if os.name == "nt":
        source.rename(target)
    else:
        os.link(source, target)
        source.unlink()


def publish_export(
    folder: Path,
    files: Sequence[Path],
    replace: bool,
    stopping: Callable[[], bool],
    sources: Sequence[str] = (),
    earlier: EarlierExport | None = None,
) -> list[str]:
    """Put the staged ``files`` in ``folder`` and, with ``replace``, take the earlier export away.

    The earlier files are set aside first and deleted only when every new file and the new record
    are in place. Any failure or Stop before that puts everything back. Returns a plain sentence for
    each earlier file that had to stay.
    """
    if not replace:
        earlier = NO_EARLIER_EXPORT
    elif earlier is None:
        earlier = read_earlier_export(folder, sources, stopping)
    prior = _read_record(folder / MANIFEST).files
    records = {} if replace else {path.name: prior[path.name] for path in _listed(folder, prior)}
    for file in files:
        if file.stat().st_size == 0:
            raise OSError("Empty export file")
        records[file.name] = _digest(file, stopping)
    record = {"format": "UAS-1", "id": uuid.uuid4().hex, "files": records}
    issues = list(earlier.kept)
    waiting = dict(earlier.own)
    hold = Path(tempfile.mkdtemp(dir=folder, prefix=_HOLD_PREFIX))
    try:
        atomic_save_json(hold / _JOURNAL, record)
        for file in files:
            if stopping():
                raise InterruptedError("Export stopped")
            replaced = waiting.pop(file.name.casefold(), None)
            if replaced is not None:
                replaced.move_into(hold)
            _move(file, folder / file.name)
        # Last, so that the drive never holds fewer songs than it had before.
        for own in waiting.values():
            try:
                own.move_into(hold)
            except OSError as err:
                logger.warning("Keeping %s: %s", own.path, err)
                issues.append(f"{own.path.name} could not be removed. Check the folder before playing it.")
        if stopping():
            raise InterruptedError("Export stopped")
        atomic_save_json(folder / MANIFEST, record)
    except OSError:
        _settle(folder, hold)
        raise
    _settle(folder, hold)
    return issues


def _settle(folder: Path, hold: Path) -> None:
    """Finish an exchange of exports whose new record is in place, or undo one that got less far.

    Used right after an exchange, and by the next export when the drive was pulled out during one.
    Whatever cannot be settled stays in ``hold``, where the export after that tries again.
    """
    try:
        journal = _read_record(hold / _JOURNAL)
    except (OSError, ValueError) as err:
        logger.warning("The journal in %s cannot be read: %s", hold, err)
        journal = _Record({})
    held = [path for path in hold.iterdir() if _OUTPUT.fullmatch(path.name) and path.is_file() and not _is_link(path)]
    current = _read_record(folder / MANIFEST)
    if journal.export_id and journal.export_id == current.export_id:
        for path in held:
            try:
                remove_work_file(path)
            except OSError as err:
                logger.warning("The replaced file %s could not be deleted: %s", path, err)
    else:
        _undo(folder, held, journal.files, current.files)
    try:
        if not any(not _JOURNAL_FILE.fullmatch(path.name) for path in hold.iterdir()):
            for path in list(hold.iterdir()):
                remove_work_file(path)
            hold.rmdir()
    except OSError as err:
        logger.warning("The folder %s could not be removed: %s", hold, err)


def _undo(folder: Path, held: Sequence[Path], new: Mapping[str, str], earlier: Mapping[str, str]) -> None:
    """Take the ``new`` files out of ``folder`` again and put the ``held`` files of the earlier export back."""
    held_names = {path.name.casefold() for path in held}
    # A file of the earlier export that was not set aside yet can have the name, and even the
    # content, of a new one. It must stay.
    in_place = {name.casefold() for name in earlier} - held_names
    for path in _listed(folder, new):
        try:
            if path.name.casefold() not in in_place and _digest(path, lambda: False) == new[path.name]:
                remove_work_file(path)
        except OSError as err:
            logger.error("Could not roll back %s: %s", path, err)
    for path in held:
        try:
            _move(path, folder / path.name)
        except OSError as err:
            logger.error("Could not put %s back: %s", path, err)


def settle_interrupted_exports(folder: Path) -> None:
    """Finish or undo what an export that was cut off (an unplugged drive) left in ``folder``."""
    for path in list(folder.iterdir()):
        if path.name.startswith(_HOLD_PREFIX) and path.is_dir() and not _is_link(path):
            logger.info("Settling an interrupted export in %s", folder)
            _settle(folder, path)
