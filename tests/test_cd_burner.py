"""Native CD recording tests with a simulated drive and real Windows file streams."""

from __future__ import annotations

import threading
import time
import wave
from pathlib import Path
from typing import Protocol, cast
from unittest.mock import MagicMock, patch

import pytest

from app.config import ffmpeg_path
from app.main import UltimateAudioStudio
from app.services import cd_burner as cd


class _Stream(Protocol):
    def Read(self, count: int) -> bytes: ...


@pytest.fixture(autouse=True)
def local_encoder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the real encoder when installed. CI runs unit tests before fetching FFmpeg."""
    monkeypatch.setattr(cd, "_raw_writer", lambda _writer: None)
    if Path(ffmpeg_path).is_file():
        return

    def encode(source: Path, dest: Path, *_args: object) -> bool | None:
        if not source.is_file():
            return None
        with wave.open(str(source), "rb") as audio:
            dest.write_bytes(audio.readframes(audio.getnframes()))
        return True

    monkeypatch.setattr(cd, "encode_cd_track", encode)


def _song(path: Path, sample: int) -> str:
    with wave.open(str(path), "wb") as audio:
        audio.setparams((2, 2, 44100, 0, "NONE", "NONE"))
        audio.writeframes(sample.to_bytes(2, "little") * 2000)
    return str(path)


def _burn(files: list[str], writer: MagicMock, cancel: bool = False) -> None:
    with patch.object(cd, "_blank_writer", return_value=writer):
        cd.burn_cd(files, False, threading.Event(), lambda: not cancel, lambda _: None, lambda _: None)


def test_native_burn(studio: UltimateAudioStudio, tmp_path: Path) -> None:
    """The button writes real raw samples in playlist order and waits for finalization."""
    a = _song(tmp_path / "a.wav", 1)
    b = _song(tmp_path / "b.wav", 2)
    studio.playlist_files = [b, a, b]
    studio.even_volume.set(False)
    assert studio.export_var.get() == "CD"
    assert studio.f_usb.winfo_manager() == ""
    assert studio.cd_hint.winfo_manager() == "pack"
    assert "Burn Audio CD" in studio.btn_export.cget("text")
    samples: list[bytes] = []
    closing = threading.Event()
    release = threading.Event()

    def read(stream: object) -> None:
        samples.append(cast(_Stream, stream).Read(1000000))

    def finish() -> None:
        closing.set()
        assert release.wait(10)

    writer = MagicMock(FreeSectorsOnMedia=1200)
    writer.AddAudioTrack.side_effect = read
    writer.ReleaseMedia.side_effect = finish
    with (
        patch.object(cd, "_blank_writer", return_value=writer),
        patch("app.ui.dialogs.show_info") as info,
        patch("os.startfile") as launch,
    ):
        studio.btn_export.invoke()
        deadline = time.monotonic() + 10
        try:
            while not closing.is_set() and time.monotonic() < deadline:
                studio.root.update()
            assert closing.is_set()
            studio.request_close()
            studio.cancel_export()
            assert not studio._is_shutting_down and studio.export_ctrl.writing_cd
            info.assert_not_called()
        finally:
            release.set()
        while not info.called and time.monotonic() < deadline:
            studio.root.update()
        assert info.call_args.args[1] == "Your CD is ready"
        assert "music only" in info.call_args.args[2]
        launch.assert_not_called()
    assert [track[:4] for track in samples] == [b"\x02\0" * 2, b"\x01\0" * 2, b"\x02\0" * 2]
    assert all(len(track) == 300 * cd.SECTOR_BYTES and not any(track[4000:]) for track in samples)


def test_disc_too_small(tmp_path: Path) -> None:
    """Account for pauses and short tracks before committing the first song."""
    writer = MagicMock(FreeSectorsOnMedia=749)
    with pytest.raises(cd.BurnError, match="fit"):
        _burn([_song(tmp_path / "a.wav", 1)] * 2, writer)
    writer.AddAudioTrack.assert_not_called()
    writer.ReleaseMedia.assert_called_once()


@pytest.mark.parametrize("step", ["AddAudioTrack", "ReleaseMedia"])
def test_failed_burn(tmp_path: Path, step: str) -> None:
    """Windows failures cannot be reported as success."""
    writer = MagicMock(FreeSectorsOnMedia=301)
    getattr(writer, step).side_effect = cd.pythoncom.com_error(-1, "drive failed", None, None)
    with pytest.raises(cd.BurnError, match="incomplete"):
        _burn([_song(tmp_path / "a.wav", 1)], writer)
    writer.ReleaseMedia.assert_called_once()


def test_abort_before_write(tmp_path: Path) -> None:
    """Cancel, bad input and excess track count all leave the disc untouched."""
    writer = MagicMock()
    song = _song(tmp_path / "a.wav", 1)
    with pytest.raises(InterruptedError):
        _burn([song], writer, cancel=True)
    with pytest.raises(cd.BurnError, match="missing"):
        _burn([song, str(tmp_path / "missing.wav")], writer)
    with pytest.raises(cd.BurnError, match="99"):
        _burn([song] * 100, writer)
    writer.PrepareMedia.assert_not_called()


def test_only_one_blank_disc() -> None:
    """Never erase a used disc or choose arbitrarily between blank discs."""
    master = MagicMock(Count=0)
    writer = MagicMock(MediaPhysicallyBlank=False)

    def dispatch(name: str) -> MagicMock:
        return {
            "IMAPI2.MsftDiscMaster2": master,
            "IMAPI2.MsftDiscRecorder2": MagicMock(),
            "IMAPI2.MsftDiscFormat2TrackAtOnce": writer,
        }[name]

    with patch.object(cd, "Dispatch", dispatch):
        with pytest.raises(cd.BurnError, match="No CD burner"):
            cd._blank_writer()
        master.Count = 1
        with pytest.raises(cd.BurnError, match="blank CD-R"):
            cd._blank_writer()
        writer.MediaPhysicallyBlank = True
        assert cd._blank_writer() is writer
        master.Count = 2
        with pytest.raises(cd.BurnError, match="just one"):
            cd._blank_writer()
    writer.PrepareMedia.assert_not_called()


def test_stop_during_preparation(tmp_path: Path) -> None:
    """Stop between songs leaves the disc alone and removes all temporary tracks."""
    token = threading.Event()
    writer = MagicMock()
    song = _song(tmp_path / "song.wav", 1)
    with (
        patch.object(cd.tempfile, "gettempdir", return_value=str(tmp_path)),
        patch.object(cd, "_blank_writer", return_value=writer),
        pytest.raises(InterruptedError),
    ):
        cd.burn_cd([song, song], False, token, lambda: True, lambda _: token.set(), lambda _: None)
    writer.PrepareMedia.assert_not_called()
    assert list(tmp_path.iterdir()) == [Path(song)]


def test_blank_disc_instructions(studio: UltimateAudioStudio) -> None:
    """Return to an enabled Burn button after a missing or unsuitable disc."""
    studio.export_var.set("CD")
    studio.on_export_target_changed()
    studio._begin_export("Preparing CD...", "Checking")
    with patch("app.ui.dialogs.show_warning") as warning:
        studio._cd_failed(cd.BurnError(cd.BLANK_DISC))
    assert "blank CD-R" in warning.call_args.args[2]
    assert "Burn Audio CD" in studio.btn_export.cget("text")
    assert str(studio.btn_export.cget("state")) == "normal"
    assert studio.cd_hint.winfo_manager() == "pack"
    assert not studio._exporting
