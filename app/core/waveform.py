"""Waveform peak extraction and coordinate translation logic."""

from __future__ import annotations

import array
import logging
import math
import operator
import subprocess
import tempfile
import threading
import time
import wave
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from app.config import CREATE_NO_WINDOW, ffmpeg_path, run_ffmpeg
from app.core.metadata import read_track_metadata

logger = logging.getLogger(__name__)
SpawnCallback = Callable[[subprocess.Popen[bytes]], None]


ANALYSIS_RATE_HZ = 4000
# FFmpeg decodes many times faster than the music plays, so a twentieth of the song's length (plus a
# margin) is plenty even on a slow PC. The fixed 25 seconds this replaces was too short there for a
# recording of an hour or two, which then never got a waveform.
_ANALYSIS_TIMEOUT_MIN_SEC = 25
_ANALYSIS_TIMEOUT_MAX_SEC = 300
_ANALYSIS_TIMEOUT_UNKNOWN_SEC = 60
_BLOCK_SECONDS = 0.4
_ABSOLUTE_GATE_DB = -70.0
_RELATIVE_GATE_DB = -10.0


@dataclass(slots=True, frozen=True)
class AudioAnalysis:
    """Waveform peaks (normalized 0..1 for drawing) plus the track's un-normalized loudness."""

    peaks: list[float]
    loudness_db: float | None


def _mean_square_db(mean_square: float) -> float:
    return 10.0 * math.log10(mean_square) if mean_square > 0 else -200.0


def measure_loudness_db(samples: Sequence[int], block_size: int) -> float | None:
    """Estimate programme loudness in dBFS from raw 16-bit PCM using gated block RMS.

    Mirrors EBU R128 gating (400 ms blocks, -70 dB absolute gate, -10 dB relative gate)
    without K-weighting, so quiet intros and silences do not drag the estimate down.
    Unlike the drawing peaks, this is NOT normalized, so loud and quiet tracks differ.
    """
    n = len(samples)
    if n == 0 or block_size <= 0:
        return None
    return _gated_loudness(
        [
            _mean_square(samples[start : start + block_size])
            for start in range(0, n, block_size)
            if n - start >= block_size // 2
        ]
    )


def _mean_square(samples: Sequence[int]) -> float:
    total: int = sum(map(operator.mul, samples, samples))
    return total / (len(samples) * 32768.0 * 32768.0)


def _gated_loudness(blocks: Sequence[float]) -> float | None:
    gated = [ms for ms in blocks if _mean_square_db(ms) > _ABSOLUTE_GATE_DB]
    if not gated:
        return None
    rel_threshold = _mean_square_db(sum(gated) / len(gated)) + _RELATIVE_GATE_DB
    loud = [ms for ms in gated if _mean_square_db(ms) > rel_threshold] or gated
    return round(_mean_square_db(sum(loud) / len(loud)), 2)


def _add_peaks(peaks: list[int], samples: Sequence[int], offset: int, total: int) -> None:
    """Split each chunk at the same bar boundaries as a single full-length buffer."""
    n = len(peaks)
    start = 0
    while start < len(samples):
        index = ((offset + start + 1) * n - 1) // total
        end = min(len(samples), (index + 1) * total // n - offset)
        part = samples[start:end]
        peaks[index] = max(peaks[index], max(part), -min(part))
        start = end


def _normalize(peaks: list[int]) -> list[float]:
    maximum = max(peaks, default=0)
    return [value / maximum for value in peaks] if maximum else []


def _samples_to_peaks(samples: Sequence[int], n_bars: int) -> list[float]:
    if not samples or n_bars <= 0:
        return []
    peaks = [0] * n_bars
    _add_peaks(peaks, samples, 0, len(samples))
    return _normalize(peaks)


def _analyze_blocks(
    blocks: Iterator[Sequence[int]], total: int, block_size: int, n_bars: int, cancel: threading.Event | None
) -> AudioAnalysis:
    """Keep only bar maxima and one mean square per loudness block."""
    peaks = [0] * n_bars
    energy: list[float] = []
    offset = 0
    for block in blocks:
        if cancel and cancel.is_set():
            return AudioAnalysis([], None)
        if not block or offset + len(block) > total:
            return AudioAnalysis([], None)
        _add_peaks(peaks, block, offset, total)
        if len(block) >= block_size // 2:
            energy.append(_mean_square(block))
        offset += len(block)
    if offset != total:
        return AudioAnalysis([], None)
    return AudioAnalysis(_normalize(peaks), _gated_loudness(energy))


def _wav_blocks(reader: wave.Wave_read, step: int, size: int) -> Iterator[Sequence[int]]:
    width = reader.getsampwidth()
    stride = reader.getnchannels() * width * step
    while raw := reader.readframes(size * step):
        if width == 1:
            yield [(value - 128) << 8 for value in raw[::stride]]
        else:
            yield [
                int.from_bytes(raw[i + width - 2 : i + width], "little", signed=True)
                for i in range(0, len(raw) - width + 1, stride)
            ]


def _analysis_from_wav_file(path: Path, n_bars: int, cancel: threading.Event | None) -> AudioAnalysis | None:
    """Read the first channel directly when no decoder or sound device is available."""
    try:
        with wave.open(str(path), "rb") as reader:
            rate = reader.getframerate()
            if rate < 1 or reader.getsampwidth() not in (1, 2, 3, 4):
                return None
            step = max(1, rate // ANALYSIS_RATE_HZ)
            size = max(1, int((rate // step) * _BLOCK_SECONDS))
            count = (reader.getnframes() + step - 1) // step
            return _analyze_blocks(_wav_blocks(reader, step, size), count, size, n_bars, cancel)
    except (OSError, EOFError, wave.Error, ValueError) as err:
        logger.debug("Could not read WAV %s: %s", path.name, err)
        return None


def analysis_timeout_sec(audio_path: str | Path) -> int:
    """Seconds FFmpeg may take to decode ``audio_path`` for its waveform, scaled to the song's length."""
    duration = read_track_metadata(str(audio_path), probe_fallback=False).duration
    if duration <= 0:
        return _ANALYSIS_TIMEOUT_UNKNOWN_SEC
    return int(min(_ANALYSIS_TIMEOUT_MAX_SEC, max(_ANALYSIS_TIMEOUT_MIN_SEC, 15 + duration / 20)))


def _wait_for_decoder(
    proc: subprocess.Popen[bytes], timeout: int, cancel: threading.Event | None, on_spawn: SpawnCallback | None
) -> bool:
    deadline = time.monotonic() + timeout
    try:
        if on_spawn:
            try:
                on_spawn(proc)
            except Exception:  # A caller's notification must not strand the decoder.
                logger.exception("Waveform process notification failed")
        while not (cancel and cancel.is_set()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("Waveform decoding timed out after %s seconds", timeout)
                raise subprocess.TimeoutExpired(proc.args, timeout)
            try:
                return proc.wait(timeout=min(0.2, remaining)) == 0
            except subprocess.TimeoutExpired:
                continue
        return False
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def _decode_pcm(
    path: Path, n_bars: int, timeout: int, cancel: threading.Event | None, on_spawn: SpawnCallback | None
) -> AudioAnalysis | None:
    args = [
        str(ffmpeg_path),
        "-nostdin",
        "-threads",
        "2",
        "-i",
        str(path),
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        str(ANALYSIS_RATE_HZ),
        "-f",
        "s16le",
        "-",
    ]
    # The header can be wrong on VBR files. Count decoded frames before assigning
    # bars, without keeping two full copies of a long recording in RAM.
    with tempfile.TemporaryFile() as pcm:
        with subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=pcm, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW
        ) as proc:
            if not _wait_for_decoder(proc, timeout, cancel, on_spawn):
                return None
        count = pcm.seek(0, 2) // 2
        if not count:
            return None
        pcm.seek(0)
        size = int(ANALYSIS_RATE_HZ * _BLOCK_SECONDS)
        blocks = (array.array("h", chunk) for chunk in iter(lambda: pcm.read(2 * size), b""))
        return _analyze_blocks(blocks, count, size, n_bars, cancel)


def _mixer_analysis(path: Path, n_bars: int, cancel: threading.Event | None) -> AudioAnalysis | None:
    import pygame

    settings = pygame.mixer.get_init()
    if not settings or settings[1] != -16 or path.stat().st_size >= 20 * 1024 * 1024:
        return None
    rate, _, channels = settings
    try:
        sound = pygame.mixer.Sound(str(path))
        samples = memoryview(sound.get_raw()).cast("h")
        size = max(1, int(rate * channels * _BLOCK_SECONDS))
        blocks = (samples[i : i + size] for i in range(0, len(samples), size))
        return _analyze_blocks(blocks, len(samples), size, n_bars, cancel)
    except (pygame.error, ValueError) as err:
        logger.debug("Mixer could not decode %s: %s", path.name, err)
        return None


def _decode_wav(path: Path, n_bars: int, timeout: int, cancel: threading.Event | None) -> AudioAnalysis | None:
    with tempfile.TemporaryDirectory(prefix="uas-wave-") as folder:
        wav = Path(folder) / "decoded.wav"
        result = run_ffmpeg(
            ["-y", "-i", str(path), "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(ANALYSIS_RATE_HZ), str(wav)],
            timeout=timeout,
            ffmpeg_bin=ffmpeg_path,
            cancel_event=cancel,
        )
        return _analysis_from_wav_file(wav, n_bars, cancel) if result.returncode == 0 else None


def analyze_audio(
    audio_path: str | Path,
    n_bars: int = 220,
    cancel_event: threading.Event | None = None,
    on_process_spawned: SpawnCallback | None = None,
) -> AudioAnalysis:
    """Decode a track into normalized peaks and a loudness estimate on a worker."""
    path = Path(audio_path)
    empty = AudioAnalysis([], None)
    if n_bars <= 0 or (cancel_event and cancel_event.is_set()) or not path.is_file():
        return empty
    timeout = analysis_timeout_sec(path)
    decoders: list[Callable[[], AudioAnalysis | None]] = [
        lambda: _decode_pcm(path, n_bars, timeout, cancel_event, on_process_spawned)
    ]
    if path.suffix.lower() in (".wav", ".wave"):
        decoders.append(lambda: _analysis_from_wav_file(path, n_bars, cancel_event))
    decoders.extend(
        (lambda: _mixer_analysis(path, n_bars, cancel_event), lambda: _decode_wav(path, n_bars, timeout, cancel_event))
    )
    for decode in decoders:
        if cancel_event and cancel_event.is_set():
            break
        try:
            result = decode()
        except subprocess.TimeoutExpired:
            break
        except (OSError, ValueError) as err:
            logger.debug("Waveform decoder unavailable for %s: %s", path.name, err)
            continue
        if result is not None and not (cancel_event and cancel_event.is_set()):
            return result
    return empty


def extract_waveform_peaks(
    audio_path: str,
    n_bars: int = 220,
    cancel_event: threading.Event | None = None,
    on_process_spawned: Callable[[subprocess.Popen[bytes]], None] | None = None,
) -> list[float]:
    """Fast downsampled audio peak extraction for waveform visualization with accurate binning and timeout.

    Returns a list of float peak values between 0.0 and 1.0, or [] if extraction fails.
    """
    return analyze_audio(audio_path, n_bars, cancel_event, on_process_spawned).peaks


def get_waveform_bounds(
    track_duration: float, clip_start: float, clip_end: float, zoomed: bool = False
) -> tuple[float, float]:
    """Calculate the visible start and end seconds on the waveform canvas."""
    if not zoomed or track_duration <= 0:
        return 0.0, max(track_duration, 1.0)
    start_b = max(0.0, clip_start - 5.0)
    end_b = min(track_duration, clip_end + 5.0)
    if end_b <= start_b:
        end_b = min(track_duration, start_b + 10.0)
    return start_b, max(end_b, start_b + 0.1)


def time_to_waveform_x(t: float, w: float, start_bound: float, end_bound: float) -> float:
    """Translate a time in seconds to an x-pixel coordinate within width w."""
    span = max(0.1, end_bound - start_bound)
    clamped_t = max(start_bound, min(end_bound, t))
    return ((clamped_t - start_bound) / span) * w


def time_from_waveform_x(px: float, w: float, start_bound: float, end_bound: float) -> float:
    """Translate an x-pixel coordinate within width w to a time in seconds."""
    span = max(0.1, end_bound - start_bound)
    ratio = max(0.0, min(1.0, px / max(1.0, float(w))))
    return start_bound + (ratio * span)
