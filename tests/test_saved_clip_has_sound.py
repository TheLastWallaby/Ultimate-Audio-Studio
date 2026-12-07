"""A clip saved with Save Clip holds the part of the song the user marked, with its sound.

The MP3 clip was cut with "-ss" after "-i", so the fades ran on the full song's clock. With
"soften" on (the default), a clip that started later than its own length had faded out before it
began: it was saved as silence, showed "Waveform preview unavailable" and played nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import ffmpeg_path, is_valid_binary
from app.core.metadata import read_track_metadata
from app.core.process_utils import run_ffmpeg
from app.core.waveform import analyze_audio
from app.services.clipper import clip_audio_worker

needs_ffmpeg = pytest.mark.skipif(not is_valid_binary(ffmpeg_path), reason="needs a working ffmpeg")


def _make_song(path: Path, seconds: int, silent_until: float = 0.0) -> Path:
    """A steady tone as a real MP3, silent for its first ``silent_until`` seconds."""
    args = ["-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if silent_until > 0:
        args += ["-af", f"volume=0:enable='lt(t,{silent_until})'"]
    result = run_ffmpeg(args + ["-c:a", "libmp3lame", "-q:a", "5", str(path)], timeout=60)
    assert result.returncode == 0, result.stderr
    return path


def _save_clip(song: Path, start: float, end: float, *, soften: bool, fade_sec: float = 1.5) -> Path:
    clip = song.with_name("clip.mp3")
    errors: list[str] = []
    clip_audio_worker(str(song), start, end, str(clip), soften=soften, fade_sec=fade_sec, on_error=errors.append)
    assert errors == []
    return clip


@needs_ffmpeg
def test_a_softened_clip_from_late_in_the_song_has_sound(tmp_path: Path) -> None:
    song = _make_song(tmp_path / "song.mp3", seconds=12)

    clip = _save_clip(song, 8.0, 10.0, soften=True, fade_sec=1.5)

    analysis = analyze_audio(str(clip), n_bars=20)
    assert analysis.peaks, "the saved clip is silent"
    assert analysis.loudness_db is not None
    # Fades of 1 s (half the clip) at each end of the clip, full volume in the middle.
    assert analysis.peaks[0] < 0.3
    assert analysis.peaks[10] > 0.9
    assert analysis.peaks[-1] < 0.3
    assert read_track_metadata(str(clip)).duration == pytest.approx(2.0, abs=0.15)


@needs_ffmpeg
def test_a_clip_is_cut_from_where_the_user_marked_it(tmp_path: Path) -> None:
    song = _make_song(tmp_path / "song.mp3", seconds=12, silent_until=6.0)

    from_the_tone = analyze_audio(str(_save_clip(song, 7.0, 9.0, soften=False)), n_bars=20)
    from_the_silence = analyze_audio(str(_save_clip(song, 2.0, 4.0, soften=False)), n_bars=20)

    assert from_the_tone.peaks and min(from_the_tone.peaks) > 0.9
    assert from_the_silence.peaks == []
