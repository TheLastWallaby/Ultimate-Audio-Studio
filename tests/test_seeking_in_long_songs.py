"""Going to a place far into a long MP3 happens on a worker, so the window does not freeze.

The mixer decodes everything before that place, and any other call to it waits until it is done.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pygame
import pytest

from app.controllers.playback_controller import PlaybackController
from app.core.audio_engine import SLOW_START_SEC, AudioEngine

FAR = SLOW_START_SEC + 840.0


@pytest.fixture
def mixer() -> Iterator[MagicMock]:
    """pygame's music player, whose ``play`` far into a song waits until the test lets it go on."""
    music = MagicMock()
    music.found = threading.Event()
    music.searching = threading.Event()

    def _play(start: float = 0.0) -> None:
        if start >= SLOW_START_SEC:
            assert threading.current_thread() is not threading.main_thread()
            music.searching.set()
            assert music.found.wait(10)

    music.play.side_effect = _play
    music.get_busy.return_value = True
    with patch("pygame.mixer.music", music):
        yield music
        music.found.set()


@pytest.fixture
def player(mixer: MagicMock, tmp_path: Path) -> PlaybackController:
    """A player in the first seconds of a long MP3."""
    song = tmp_path / "long.mp3"
    song.write_bytes(b"ID3")
    ctrl = PlaybackController(None, AudioEngine())
    ctrl.play_track(str(song))
    mixer.reset_mock()  # keeps the side effects
    return ctrl


def _wait(until: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not until() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert until()


def _seek_far(player: PlaybackController, mixer: MagicMock, place: float = FAR) -> None:
    assert player.seek(place, 7200.0) == place
    assert mixer.searching.wait(5)


def _finish(player: PlaybackController, mixer: MagicMock) -> None:
    mixer.found.set()
    _wait(lambda: not player.audio_engine._seek_running)


def test_the_clock_waits_for_the_sound(player: PlaybackController, mixer: MagicMock) -> None:
    _seek_far(player, mixer)
    time.sleep(0.05)
    assert player.current_play_seconds() == FAR
    assert player.audio_engine.is_busy()  # otherwise the player would think that the song has ended
    mixer.get_busy.assert_not_called()  # that call would freeze the window

    _finish(player, mixer)

    _wait(lambda: player.current_play_seconds() > FAR)
    assert player.current_play_seconds() < FAR + 1.0


def test_only_the_last_of_several_places_is_played(player: PlaybackController, mixer: MagicMock) -> None:
    _seek_far(player, mixer)
    player.skip_by(10.0, 7200.0)
    player.skip_by(10.0, 7200.0)
    assert player.current_play_seconds() == FAR + 20.0

    _finish(player, mixer)

    assert [call.kwargs["start"] for call in mixer.play.call_args_list] == [FAR, FAR + 20.0]
    assert FAR + 20.0 <= player.current_play_seconds() < FAR + 21.0


def test_stop_meanwhile_leaves_the_song_stopped(player: PlaybackController, mixer: MagicMock) -> None:
    _seek_far(player, mixer)
    player.stop(user=True)
    assert not player.audio_engine.is_busy()
    mixer.stop.assert_not_called()

    _finish(player, mixer)

    mixer.stop.assert_called_once()
    mixer.unload.assert_called_once()  # Windows can then rename or delete the file
    assert player.current_play_seconds() == 0.0


def test_pause_and_volume_meanwhile_count_when_the_place_is_found(player: PlaybackController, mixer: MagicMock) -> None:
    _seek_far(player, mixer)
    player.pause()
    player.audio_engine.set_volume(0.5)
    mixer.pause.assert_not_called()
    mixer.set_volume.assert_not_called()

    _finish(player, mixer)

    mixer.pause.assert_called_once()
    mixer.set_volume.assert_called_once_with(0.25)
    assert player.is_paused
    assert player.current_play_seconds() == FAR
    player.unpause()
    mixer.unpause.assert_called_once()
    _wait(lambda: player.current_play_seconds() > FAR)


def test_pause_and_resume_meanwhile_plays_on(player: PlaybackController, mixer: MagicMock) -> None:
    _seek_far(player, mixer)
    player.pause()
    player.unpause()

    _finish(player, mixer)

    mixer.pause.assert_not_called()
    _wait(lambda: player.current_play_seconds() > FAR)


def test_another_song_is_not_stopped_by_the_old_search(
    player: PlaybackController, mixer: MagicMock, tmp_path: Path
) -> None:
    other = tmp_path / "other.mp3"
    other.write_bytes(b"ID3")
    _seek_far(player, mixer)
    threading.Timer(0.1, mixer.found.set).start()

    player.play_track(str(other))

    names = [call[0] for call in mixer.mock_calls]
    assert names.index("unload") < names.index("load")  # the old song was let go before the new one
    assert "stop" not in names[names.index("load") :]
    mixer.load.assert_called_once_with(str(other))
    assert player.audio_engine.is_busy()
    assert player.current_play_seconds() < 1.0


def test_a_place_that_cannot_be_played_ends_the_song(player: PlaybackController, mixer: MagicMock) -> None:
    mixer.play.side_effect = pygame.error("damaged")
    mixer.get_busy.return_value = False

    player.seek(FAR, 7200.0)
    _wait(lambda: not player.audio_engine._seek_running)

    assert not player.audio_engine.is_busy()


@pytest.mark.parametrize(("name", "place"), [("song.mp3", 30.0), ("song.wav", 30.0)])
def test_quick_places_start_at_once(mixer: MagicMock, tmp_path: Path, name: str, place: float) -> None:
    song = tmp_path / name
    song.write_bytes(b"data")
    ctrl = PlaybackController(None, AudioEngine())

    ctrl.play_track(str(song), place)

    mixer.play.assert_called_once_with(start=place)
    assert not ctrl.audio_engine._seek_running
    assert ctrl.current_play_seconds() >= place
