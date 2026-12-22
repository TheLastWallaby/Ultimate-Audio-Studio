"""A playlist download ends when nothing more can work: the internet is gone or the disk is full."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core.errors import batch_problem
from app.main import UltimateAudioStudio
from app.services import downloader

NO_DNS = "ERROR: Unable to download API page: <urlopen error [Errno 11001] getaddrinfo failed>"
TIMEOUT = "ERROR: [youtube] a: The read operation timed out"
FULL = "ERROR: unable to write data: [Errno 28] No space left on device"
PRIVATE = "ERROR: [youtube] a: Private video. Sign in if you've been granted access to this video"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (NO_DNS, "offline"),
        (TIMEOUT, "maybe_offline"),
        (FULL, "full"),
        ("[WinError 112] There is not enough space on the disk", "full"),
        (PRIVATE, ""),
        ("ERROR: Unable to download webpage: HTTP Error 404: Not Found", ""),
        ("something new", ""),
        (None, ""),
    ],
)
def test_which_errors_concern_the_whole_playlist(error: str | None, expected: str) -> None:
    assert batch_problem(error) == expected


@dataclass
class _Run:
    """What a playlist download of the given outcomes reported. An outcome is an error, or "" for a song."""

    tried: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    completed: list[list[str]] = field(default_factory=list)
    stopped: list[tuple[list[str], int, str]] = field(default_factory=list)


def _run(folder: Path, *outcomes: str) -> _Run:
    run = _Run()

    def _download(
        url: str,
        _lib: str,
        _cancel: object,
        _progress: object,
        on_success: Callable[[str], None],
        _on_cancelled: object,
        on_error: Callable[[str], None],
    ) -> None:
        run.tried.append(url)
        outcome = outcomes[int(url)]
        if outcome:
            on_error(outcome)
        else:
            on_success(f"{url}.mp3")

    entries = [{"url": str(index), "title": f"Song {index}"} for index in range(len(outcomes))]
    with patch.object(downloader, "download_audio_worker", _download):
        downloader.download_playlist_worker(
            entries,
            str(folder),
            threading.Event(),
            on_track_failed=lambda _i, _t, title, _err: run.failed.append(title),
            on_batch_complete=lambda files, _total: run.completed.append(list(files)),
            on_batch_stopped=lambda files, total, err: run.stopped.append((list(files), total, err)),
        )
    return run


@pytest.mark.parametrize("error", [NO_DNS, FULL])
def test_the_rest_is_not_tried_without_internet_or_space(tmp_path: Path, error: str) -> None:
    run = _run(tmp_path, "", PRIVATE, error, "", "")

    assert run.tried == ["0", "1", "2"]
    assert run.stopped == [(["0.mp3"], 5, error)]
    assert run.failed == ["Song 1"]  # the one the connection cost is not that song's fault
    assert run.completed == []


def test_one_timeout_is_the_trouble_of_that_song(tmp_path: Path) -> None:
    run = _run(tmp_path, "", TIMEOUT, "", TIMEOUT, PRIVATE, TIMEOUT)

    assert len(run.tried) == 6
    assert run.failed == ["Song 1", "Song 3", "Song 4", "Song 5"]  # in order, none forgotten
    assert run.completed == [["0.mp3", "2.mp3"]]
    assert run.stopped == []


def test_two_timeouts_in_a_row_end_the_download(tmp_path: Path) -> None:
    run = _run(tmp_path, "", TIMEOUT, TIMEOUT, "", "")

    assert run.tried == ["0", "1", "2"]
    assert run.stopped == [(["0.mp3"], 5, TIMEOUT)]


def test_a_library_that_cannot_be_made_is_reported(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"")
    errors: list[str] = []
    downloader.download_playlist_worker(
        [{"url": "0"}], str(tmp_path / "file" / "lib"), threading.Event(), on_error=errors.append
    )
    assert len(errors) == 1


def _warnings(dialog: MagicMock) -> dict[str, str]:
    """Title and text of every warning shown."""
    return {call.args[1]: call.args[2] for call in dialog.call_args_list}


@pytest.mark.parametrize(
    ("error", "reason", "step"),
    [(NO_DNS, "internet connection was lost", "connected to the internet"), (FULL, "disk is full", "Recycle Bin")],
)
def test_the_window_explains_it_and_keeps_the_link(
    studio: UltimateAudioStudio, tmp_path: Path, error: str, reason: str, step: str
) -> None:
    link = "https://www.youtube.com/playlist?list=PL1"
    studio.library_folder = str(tmp_path)
    studio.entry_url.delete(0, "end")
    studio.entry_url.insert(0, link)
    probed = {"title": "Mix", "entries": [{"url": str(index), "title": f"Song {index}"} for index in range(5)]}

    def _download(url: str, *callbacks: Callable[[str], None], on_duplicate: Callable[[str], None]) -> None:
        if url == "0":
            on_duplicate("Have.mp3")
        elif url == "1":
            callbacks[-3]("New.mp3")
        else:
            callbacks[-1](error)

    with (
        patch.object(downloader, "download_audio_worker", _download),
        patch("app.ui.dialogs.show_warning") as warning,
    ):
        studio._start_playlist_download(link, probed)
        deadline = time.monotonic() + 5
        # By title: on a PC without FFmpeg the window adds a warning of its own.
        while "Playlist Download Stopped" not in (shown := _warnings(warning)) and time.monotonic() < deadline:
            studio.root.update()
            time.sleep(0.01)

    text = shown["Playlist Download Stopped"]
    assert reason in text and step in text
    assert "1 of 5 songs were saved" in text
    assert "1 song(s) were already in your Library" in text
    assert studio.entry_url.get() == link
    assert studio.busy_reason() is None
    assert not studio.download_ctrl.is_downloading
