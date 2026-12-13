"""Encode a single Latin-1 CD-Text block for the lead-in of a Windows raw CD image."""

from __future__ import annotations

import binascii
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.core.metadata import read_track_metadata
from app.core.process_utils import CancelToken

# IMAPI starts raw images at 95:00:00, followed by a two-second pregap and a 90-second lead-out.
LEAD_IN = 5 * 60 * 75
PREGAP = 2 * 75
LEAD_OUT = 90 * 75
RW_BYTES = 96
RAW_BYTES = 2352 + RW_BYTES


@dataclass(frozen=True, slots=True)
class DiscText:
    """One cycle of R-W symbols and any limitations to explain after recording."""

    symbols: bytes
    simplified: bool


def _pack(kind: int, track: int, sequence: int, position: int, payload: bytes) -> bytes:
    body = bytes((kind, track, sequence, min(position, 15))) + payload.ljust(12, b"\0")
    crc = binascii.crc_hqx(body, 0) ^ 0xFFFF
    return body + crc.to_bytes(2, "big")


def _append_fields(packs: list[bytes], kind: int, fields: Sequence[bytes], limit: int) -> None:
    payload = bytearray()
    for track, field in enumerate(fields):
        for offset, value in enumerate(field[:limit] + b"\0"):
            if not payload:
                first_track, position = track, offset
            payload.append(value)
            if len(payload) == 12:
                packs.append(_pack(kind, first_track, len(packs), position, bytes(payload)))
                payload.clear()
    if payload:
        packs.append(_pack(kind, first_track, len(packs), position, bytes(payload)))


def disc_text(files: Sequence[str], playlist: str) -> DiscText:
    """Use the playlist as disc title and preserve track order, including repeats."""
    titles = [playlist.strip() or "Audio CD"]
    artists: list[str] = []
    for name in files:
        tags = read_track_metadata(name, probe_fallback=False)
        titles.append(tags.title or Path(name).stem)
        artists.append(tags.artist)
    if any(artists):
        artists.insert(0, artists[0] if len(set(artists)) == 1 else "Various Artists")
    else:
        artists.clear()

    simplified = False

    def encode(value: str) -> bytes:
        nonlocal simplified
        text = unicodedata.normalize("NFC", value).replace("’", "'").replace("–", "-").replace("—", "-")
        clean = "".join(c if c.isprintable() else " " for c in text)
        data = clean.encode("latin-1", errors="replace")
        simplified |= data.decode("latin-1") != value
        return data

    names = list(map(encode, titles))
    performers = list(map(encode, artists))

    # One language block permits 256 packs including the three size records.
    # Limit only the longest fields so the final songs still get their own names.
    def count(group: list[bytes], limit: int) -> int:
        return (sum(min(len(item), limit) + 1 for item in group) + 11) // 12

    low, high = 0, 253 * 12
    while low < high:
        mid = (low + high + 1) // 2
        if count(names, mid) + count(performers, mid) <= 253:
            low = mid
        else:
            high = mid - 1
    limit = low
    simplified |= any(len(field) > limit for field in names + performers)
    counts = [count(names, limit), count(performers, limit)]

    packs: list[bytes] = []
    _append_fields(packs, 0x80, names, limit)
    _append_fields(packs, 0x81, performers, limit)
    size = bytearray(36)
    size[1:3] = bytes((1, len(files)))
    size[4:6] = bytes(counts)
    size[19] = 3
    size[20] = len(packs) + 2
    size[28] = 9  # English, with character code 0 (ISO-8859-1).
    for index in range(3):
        packs.append(_pack(0x8F, index, len(packs), 0, bytes(size[index * 12 : index * 12 + 12])))

    # Each byte contributes six bits. Windows supplies P and Q in the top two bits.
    symbols = bytearray()
    for pack in packs:
        word = int.from_bytes(pack, "big")
        symbols.extend((word >> shift) & 63 for shift in range(138, -1, -6))
    return DiscText(bytes(symbols), simplified)


class ImageStream(Protocol):
    """Read-only part of the Windows raw image stream."""

    def Read(self, size: int) -> bytes:
        """Read a sector-aligned chunk."""


def write_image(path: Path, source: ImageStream, text: DiscText, leadout: int, token: CancelToken) -> None:
    """Embed R-W only in the lead-in and preserve Windows' timing, TOC and samples."""
    # IMAPI's AddSubcodeRWGenerator advances independently when WriteMedia seeks.
    # Materialize once so each sector keeps its own subchannels on any drive.
    length = LEAD_IN * RW_BYTES
    symbols = (text.symbols * (length // len(text.symbols) + 1))[:length]
    sectors = LEAD_IN + PREGAP + leadout + LEAD_OUT
    with path.open("xb") as output:
        for start in range(0, sectors, 256):
            if token.is_set():
                raise InterruptedError
            count = min(256, sectors - start)
            chunk = bytearray(source.Read(count * RAW_BYTES))
            if len(chunk) != count * RAW_BYTES:
                raise OSError("Incomplete audio CD image")
            for index in range(min(count, LEAD_IN - start)):
                offset = (index + 1) * RAW_BYTES - RW_BYTES
                pos = (start + index) * RW_BYTES
                for byte in range(RW_BYTES):
                    chunk[offset + byte] = (chunk[offset + byte] & 0xC0) | symbols[pos + byte]
            output.write(chunk)
