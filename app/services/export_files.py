"""Track ownership of verified exports and publish completed files without overwriting songs."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path

from app.core.file_utils import atomic_save_json

logger = logging.getLogger(__name__)
MANIFEST = "00_UAS_export.json"
_OUTPUT = re.compile(r"(?:[0-9]{2,} - .+\.(?:mp3|wav)|00_.+\.m3u8?)", re.I)


def _digest(path: Path, stopping: Callable[[], bool]) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            if stopping():
                raise InterruptedError("Export stopped")
            digest.update(block)
    return digest.hexdigest()


def _read(folder: Path) -> dict[str, str]:
    manifest = folder / MANIFEST
    if manifest.is_symlink():
        raise ValueError("Unexpected export record")
    try:
        data: object = json.loads(manifest.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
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
    return result


def _listed(folder: Path, records: dict[str, str]) -> list[Path]:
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
        return [str(path) for path in _listed(root, _read(root))]
    except (ValueError, OSError) as err:
        logger.warning("Could not inspect prior export in %s: %s", root, err)
        return []


def _publish(source: Path, target: Path) -> None:
    # Windows rename refuses collisions. POSIX rename silently replaces them.
    if os.name == "nt":
        source.rename(target)
    else:
        os.link(source, target)


def publish_export(
    folder: Path, files: Sequence[Path], replace: bool, stopping: Callable[[], bool], sources: Sequence[str] = ()
) -> list[str]:
    """Commit staged output before retiring any unchanged files from the previous export."""
    prior = _read(folder)
    listed = _listed(folder, prior)
    old = listed if replace else []
    records = {} if replace else {p.name: prior[p.name] for p in listed}
    for file in files:
        if file.stat().st_size == 0:
            raise OSError("Empty export file")
        records[file.name] = _digest(file, stopping)
    published: list[Path] = []
    try:
        for file in files:
            if stopping():
                raise InterruptedError("Export stopped")
            target = folder / file.name
            _publish(file, target)
            published.append(target)
        if stopping():
            raise InterruptedError("Export stopped")
        atomic_save_json(folder / MANIFEST, {"format": "UAS-1", "files": records})
    except OSError:
        for target in published:
            try:
                if not target.is_symlink() and _digest(target, lambda: False) == records[target.name]:
                    target.unlink()
            except OSError as err:
                logger.error("Could not roll back %s: %s", target, err)
        raise
    return _retire_previous(old, prior, sources, stopping)


def _retire_previous(
    old: Sequence[Path], prior: dict[str, str], sources: Sequence[str], stopping: Callable[[], bool]
) -> list[str]:
    issues: list[str] = []
    protected = {str(Path(name).absolute()).casefold() for name in sources}
    for path in old:
        if stopping():
            issues.append("The new songs were saved. Some earlier files were kept. Check the folder before playing it.")
            break
        if str(path.absolute()).casefold() in protected:
            issues.append(f"{path.name} was kept because it is a source song.")
            continue
        try:
            if path.is_symlink() or _digest(path, stopping) != prior[path.name]:
                issues.append(f"{path.name} changed and was kept.")
            else:
                path.unlink()
        except OSError as err:
            logger.warning("Keeping %s: %s", path, err)
            issues.append(f"{path.name} could not be removed. Check the folder before playing it.")
    return issues
