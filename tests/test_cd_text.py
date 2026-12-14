"""Read back raw Windows CD images without touching a physical drive."""

from __future__ import annotations

import binascii
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol, cast
from unittest.mock import MagicMock, patch

import pytest
from win32com.server.util import wrap

from app.main import UltimateAudioStudio
from app.models import TrackMetadata
from app.services import cd_burner as cd
from app.services import cd_text


class _Stream(Protocol):
    def Read(self, size: int) -> bytes: ...
    def Seek(self, offset: int, origin: int) -> int: ...


def _packs(symbols: bytes) -> list[bytes]:
    result = []
    for offset in range(0, len(symbols), 24):
        word = 0
        for symbol in symbols[offset : offset + 24]:
            word = word * 64 + (symbol & 63)
        pack = word.to_bytes(18, "big")
        assert pack[2] == len(result)
        assert binascii.crc_hqx(pack[:16], 0) == 65535 - int.from_bytes(pack[16:], "big")
        result.append(pack)
        if pack[:2] == b"\x8f\x02":
            break
    return result


def _fields(packs: list[bytes], kind: int) -> list[str]:
    return b"".join(p[4:16] for p in packs if p[0] == kind).decode("latin-1").rstrip("\0").split("\0")


def test_read_actual_windows_image(tmp_path: Path) -> None:
    """Verify lead-in, timing and audio through the same IStream the drive receives."""
    first = tmp_path / "01.pcm"
    second = tmp_path / "02.pcm"
    first.write_bytes(bytes([1]) * 2352 * 300)
    second.write_bytes(bytes([2]) * 2352 * 300)
    tags = [TrackMetadata(title="Café on the corner", artist="One"), TrackMetadata(artist="Two")]
    with patch.object(cd_text, "read_track_metadata", side_effect=tags):
        text = cd_text.disc_text(["a.mp3", "Second.wav"], "Sunday")
    image = cd._raw_image([first, second], text, threading.Event())
    assert image.leadout == 750
    assert image.starts == (0, 450)
    stream = cast(_Stream, cd.open_stream(image.path))

    def sector(index: int) -> bytes:
        stream.Seek(index * 2448, 0)
        return stream.Read(2448)

    assert sector(22650)[:2352] == bytes([1]) * 2352
    assert sector(23100)[:2352] == bytes([2]) * 2352
    for index in (22500, 22650, 23100, 23400):
        assert not any(value & 63 for value in sector(index)[2352:])
    assert any(value & 0x40 for value in sector(0)[2352:])
    assert any(value & 63 for value in sector(22499)[2352:])
    packs = _packs(b"".join(sector(index)[2352:] for index in range(3)))
    assert _fields(packs, 0x80) == ["Sunday", "Café on the corner", "Second"]
    assert _fields(packs, 0x81) == ["Various Artists", "One", "Two"]
    assert packs[1][1:4] == bytes([1, 1, 5])
    size = b"".join(p[4:16] for p in packs[-3:])
    assert size[:6] == bytes([0, 1, 2, 0, 3, 2])
    assert (size[19], size[20], size[28]) == (3, len(packs) - 1, 9)


def test_full_cd_keeps_every_track() -> None:
    """Long or unsupported text should never push later songs out of the list."""
    tags = TrackMetadata(title="🎵" + "a" * 80, artist="Artist")
    with patch.object(cd_text, "read_track_metadata", return_value=tags):
        text = cd_text.disc_text(["song.mp3"] * 99, "Mix")
    packs = _packs(text.symbols)
    assert text.simplified and len(packs) <= 256
    assert len(_fields(packs, 0x80)) == 100
    assert _fields(packs, 0x81) == ["Artist"] * 100


@pytest.mark.parametrize("failure", ["none", "full", "write", "close"])
def test_raw_recording(tmp_path: Path, failure: str) -> None:
    """Never retry a partial CD through track-at-once."""
    writer = MagicMock()
    raw = MagicMock(LastPossibleStartOfLeadout=299 if failure == "full" else 300)
    if failure in ("write", "close"):
        method = raw.WriteMedia if failure == "write" else raw.ReleaseMedia
        method.side_effect = cd.pythoncom.com_error(-1, "drive failed", None, None)
    track = tmp_path / "test.pcm"
    track.write_bytes(bytes(2352 * 300))
    with (
        patch.object(cd, "_raw_writer", return_value=raw),
        patch.object(cd, "_raw_image", return_value=cd.RawImage(track, (0,), 300)),
        patch.object(cd_text, "read_track_metadata", return_value=TrackMetadata()),
    ):

        def record() -> str:
            return cd._record_disc(
                writer, [track], 300, ["a.mp3"], "Mix", threading.Event(), lambda: True, lambda _: None, lambda _: None
            )

        if failure == "none":
            assert record() == ""
        else:
            with pytest.raises(cd.BurnError if failure == "full" else cd.pythoncom.com_error):
                record()
    assert raw.RequestedSectorType == 3
    assert raw.WriteMedia.call_count == int(failure != "full")
    raw.ReleaseMedia.assert_called_once()
    writer.PrepareMedia.assert_not_called()


def test_drive_capability() -> None:
    """Use the selected burner only when raw R-W writing is available."""
    writer = MagicMock()
    raw = MagicMock(SupportedSectorTypes=(1,))
    with patch.object(cd, "Dispatch", return_value=raw):
        assert cd._raw_writer(writer) is None
        raw.SupportedSectorTypes = (1, 3)
        assert cd._raw_writer(writer) is raw
        assert raw.Recorder is writer.Recorder
        raw.MediaPhysicallyBlank = False
        with pytest.raises(cd.BurnError):
            cd._raw_writer(writer)


def _event(lba: int, action: int = 2) -> object:
    return wrap(
        SimpleNamespace(
            _public_methods_=[],
            _public_attrs_=["CurrentAction", "LastWrittenLba"],
            CurrentAction=action,
            LastWrittenLba=lba,
        )
    )


def test_song_progress_during_write(tmp_path: Path) -> None:
    """The bar and song number must change before Windows returns from WriteMedia."""
    raw = MagicMock(LastPossibleStartOfLeadout=1200)
    image = tmp_path / "disc.bin"
    image.write_bytes(b"disc")
    tracks = [tmp_path / "one.pcm", tmp_path / "two.pcm"]
    for track, sectors in zip(tracks, (300, 750), strict=True):
        track.write_bytes(bytes(sectors * 2352))
    messages: list[str] = []
    values: list[float] = []
    with (
        patch.object(cd, "_raw_writer", return_value=raw),
        patch.object(cd, "_raw_image", return_value=cd.RawImage(image, (0, 450), 1200)),
        patch("win32com.client.connect.SimpleConnection") as connection,
    ):

        def write(_stream: object) -> None:
            for lba, song in [(0, 1), (299, 1), (449, 1), (450, 2), (901, 2)]:
                sink = connection.call_args.args[1]
                sink.Update(raw, _event(lba))
                assert messages[-1] == f"Burning song {song} of 2"
            assert 50 < values[0] < values[-1] < 98

        raw.WriteMedia.side_effect = write
        cd._record_disc(
            MagicMock(),
            tracks,
            1200,
            ["one.wav", "two.wav"],
            "Mix",
            threading.Event(),
            lambda: True,
            values.append,
            messages.append,
        )
        connection.return_value.Disconnect.assert_called_once()
        connection.call_args.args[1].Update(raw, _event(1150))
    assert messages[-1] == "Finishing the CD"
    assert values[-1] == 98


def test_windows_progress_subscription(tmp_path: Path) -> None:
    """Exercise Windows event registration and dispatch without selecting a drive."""
    image = cd.RawImage(tmp_path / "disc.bin", (0, 450), 1200)
    values: list[float] = []
    messages: list[str] = []
    sink = cd.BurnProgress(image, values.append, messages.append)
    writer = cd.Dispatch("IMAPI2.MsftDiscFormat2RawCD")
    with sink.listen(writer) as connected:
        assert connected
        listener = wrap(sink)
        for sector, action in [(-1, 2), (0, 1), (299, 2), (599, 2), (599, 2), (0, 2), (1200, 3)]:
            listener.Invoke(512, 0, 1, 0, writer, _event(sector, action))
    assert values == [62, 74]
    assert messages == ["Burning song 1 of 2", "Burning song 2 of 2"]


def test_progress_unavailable(tmp_path: Path) -> None:
    """A recorder without notifications must still write and finalize the CD once."""
    image = cd.RawImage(tmp_path / "disc.bin", (0,), 300)
    image.path.write_bytes(b"disc")
    raw = MagicMock(LastPossibleStartOfLeadout=300)
    values: list[float] = []
    with patch(
        "win32com.client.connect.SimpleConnection", side_effect=cd.pythoncom.com_error(-1, "unsupported", None, None)
    ):
        cd._write_image(raw, image, lambda: True, values.append, lambda _: None)
    raw.WriteMedia.assert_called_once()
    raw.ReleaseMedia.assert_called_once()
    assert values == [98]


def test_window_updates_while_drive_is_busy(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    """The second song and its progress reach Tk before the recorder returns."""
    image = tmp_path / "test.bin"
    image.write_bytes(b"disc")
    studio.playlist_files = [str(image), str(image)]
    studio.even_volume.set(False)
    raw = MagicMock(LastPossibleStartOfLeadout=1200)
    release = threading.Event()

    def encode(_source: Path, dest: Path, *_args: object) -> bool:
        dest.write_bytes(bytes(2352 * 300))
        return True

    with (
        patch.object(cd, "_blank_writer"),
        patch.object(cd, "_raw_writer", return_value=raw),
        patch.object(cd, "encode_cd_track", encode),
        patch.object(cd, "_raw_image", return_value=cd.RawImage(image, (0, 450), 1200)),
        patch("win32com.client.connect.SimpleConnection") as connection,
        patch("app.ui.dialogs.show_info") as info,
        patch.object(studio, "_cached_duration", return_value=4.0),
    ):

        def write(_stream: object) -> None:
            sink = connection.call_args.args[1]
            sink.Update(raw, _event(599))
            assert release.wait(15)

        raw.WriteMedia.side_effect = write
        studio.btn_export.invoke()
        deadline = time.monotonic() + 10
        try:
            while studio.prog_export["value"] != 74 and time.monotonic() < deadline:
                studio.root.update()
                time.sleep(0.01)
            assert studio.prog_export["value"] == 74
            assert studio.cd_hint.cget("text") == "Burning song 2 of 2"
            assert studio.export_ctrl.writing_cd
            info.assert_not_called()
        finally:
            release.set()
        while not info.called and time.monotonic() < deadline:
            studio.root.update()
            time.sleep(0.01)
        assert info.called
