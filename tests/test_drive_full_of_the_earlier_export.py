"""A drive that is full because of the earlier export says so, and says how to make room."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from app.controllers.export_controller import UsbTarget
from app.main import UltimateAudioStudio

MB = 1024**2


def _warning(studio: UltimateAudioStudio, target: UsbTarget, needed: int, answer: str = "replace") -> str:
    with (
        patch("app.ui.dialogs.ask_choice", return_value=answer),
        patch("app.ui.dialogs.show_warning") as warning,
        patch.object(studio.export_ctrl, "start_usb_export") as start,
    ):
        studio._usb_target_checked(["a.mp3"], False, "USB", "X:\\", "Trip: 1", target, needed, lambda _path: 1.0)
    start.assert_not_called()  # nothing on the drive was touched
    assert warning.call_args.args[1] == "Not Enough Space on the USB Drive"
    return str(warning.call_args.args[2])


@pytest.mark.parametrize("answer", ["replace", "keep"])
def test_the_earlier_songs_are_named_as_the_reason(studio: UltimateAudioStudio, answer: str) -> None:
    target = UsbTarget(True, ("01 - Old.mp3",), previous_bytes=700 * MB, free_bytes=100 * MB)

    text = _warning(studio, target, 750 * MB, answer)

    assert "100 MB of free space" in text
    assert "earlier export of 'Trip: 1' take up 700 MB" in text
    assert "delete the folder 'Trip_ 1'" in text  # as it is called on the drive


def test_the_earlier_songs_are_not_blamed_when_removing_them_would_not_help(studio: UltimateAudioStudio) -> None:
    target = UsbTarget(True, ("01 - Old.mp3",), previous_bytes=50 * MB, free_bytes=100 * MB)

    text = _warning(studio, target, 750 * MB)

    assert "earlier export" not in text
    assert "use a drive with more free space" in text


def test_the_folder_named_is_the_one_on_the_drive(studio: UltimateAudioStudio) -> None:
    folder = Path(studio.export_ctrl.usb_playlist_folder("X:\\", "Trip: 1"))
    assert folder.name == "Trip_ 1"
