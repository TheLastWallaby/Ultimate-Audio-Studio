"""A release is built from known versions: every library and FFmpeg are pinned, except yt-dlp."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# These must be able to move with yt-dlp, whose updates are released automatically.
FLOATING = {"yt-dlp", "certifi", "deno"}


def _lines(name: str) -> list[str]:
    lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def _pins() -> dict[str, str]:
    pins = {}
    for line in _lines("constraints.txt"):
        match = re.fullmatch(r"([a-z0-9-]+)==([0-9][0-9.]*)(?:; python_version >= \"3.11\")?", line)
        assert match, f"not an exact version: {line}"
        pins[match.group(1)] = match.group(2)
    return pins


def test_every_library_we_ask_for_is_pinned() -> None:
    requirements = _lines("requirements.txt")
    assert "-c constraints.txt" in requirements
    wanted = [line for line in requirements if not line.startswith("-")] + _lines("requirements-build.txt")
    names = {re.split(r"[\[<>=;~! ]", line, maxsplit=1)[0].lower() for line in wanted}
    assert names - FLOATING <= _pins().keys()


def test_yt_dlp_updates_are_not_held_back() -> None:
    assert not FLOATING & _pins().keys()


def test_ci_and_releases_use_the_same_ffmpeg() -> None:
    versions = []
    for name in ("ci.yml", "release.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert text.count("choco install ffmpeg") == text.count("--version=$env:FFMPEG_VERSION")
        versions += re.findall(r"FFMPEG_VERSION: '([0-9.]+)'", text)
    assert len(versions) == 2
    assert versions[0] == versions[1]
