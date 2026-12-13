"""Create earlier exports with the same ownership records as the application."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from app.services.export_files import publish_export


def previous_export(folder: Path, *names: str, content: bytes = b"x") -> None:
    """Seed a completed export without requiring an encoder."""
    with TemporaryDirectory(dir=folder) as stage:
        files = [Path(stage) / name for name in names]
        for file in files:
            file.write_bytes(content)
        publish_export(folder, files, False, lambda: False)
