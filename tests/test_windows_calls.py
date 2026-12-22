"""The Windows-specific code: ejecting, drive queries, events between two copies of the app, windows.

Windows itself is replaced wherever a real call would touch a drive or another program's window.
"""

from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from app import platform_utils
from app.models import DriveInfo

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only")

E_DRIVE = 1 << 4
INVALID_HANDLE = ctypes.c_void_p(-1).value


# --- Safely ejecting a drive -----------------------------------------------------------------------


class _Eject:
    """A PC with a USB drive E:, and how Windows answers requests to remove it."""

    def __init__(self) -> None:
        self.present = True
        self.answers: list[tuple[bool, int, str]] = [(True, 0, "")]
        self.requests: list[int] = []
        self.device: int | None = 77

    def request(self, device: int) -> tuple[bool, int, str]:
        answer = self.answers[min(len(self.requests), len(self.answers) - 1)]
        self.requests.append(device)
        self.present = not answer[0]
        return answer


@pytest.fixture
def eject() -> Iterator[_Eject]:
    pc = _Eject()
    kernel32 = SimpleNamespace(GetLogicalDrives=lambda: E_DRIVE if pc.present else 0)
    with (
        patch.object(platform_utils.ctypes, "windll", SimpleNamespace(kernel32=kernel32)),
        patch.object(platform_utils, "list_removable_drives", return_value=[DriveInfo("E:\\", "USB", "FAT32")]),
        patch.object(platform_utils, "_flush_volume"),
        patch.object(platform_utils, "_find_disk_devinst", side_effect=lambda _letter: pc.device),
        patch.object(platform_utils, "_request_device_eject", side_effect=pc.request),
        patch.object(platform_utils.time, "sleep"),
    ):
        yield pc


def test_eject_reports_success_once_the_drive_is_gone(eject: _Eject) -> None:
    eject.answers = [(False, 6, "Explorer"), (True, 0, "")]  # busy for a moment
    ok, message = platform_utils.safely_eject_usb_drive("e:\\")
    assert ok and "You can now unplug it" in message
    assert eject.requests == [77, 77]


def test_eject_refused_by_an_open_file_says_what_to_do(eject: _Eject) -> None:
    eject.answers = [(False, 6, "Explorer")]
    ok, message = platform_utils.safely_eject_usb_drive("E:")
    assert not ok and "still being used" in message and "Close any File Explorer windows" in message
    assert len(eject.requests) == 3


def test_eject_does_not_believe_windows_while_the_drive_is_still_there(eject: _Eject) -> None:
    with patch.object(platform_utils, "_request_device_eject", return_value=(True, 0, "")):
        ok, message = platform_utils.safely_eject_usb_drive("E:")
    assert not ok and "could not be ejected" in message


def test_eject_goes_on_after_a_failed_flush_and_survives_a_failed_request(eject: _Eject) -> None:
    with patch.object(platform_utils, "_flush_volume", side_effect=OSError("denied")):
        assert platform_utils.safely_eject_usb_drive("E:")[0]
    eject.present = True
    with patch.object(platform_utils, "_request_device_eject", side_effect=OSError("no such function")):
        assert not platform_utils.safely_eject_usb_drive("E:")[0]


def test_eject_never_touches_an_internal_or_missing_drive(eject: _Eject) -> None:
    with patch.object(platform_utils, "list_removable_drives", return_value=[]):
        assert "not a removable USB drive" in platform_utils.safely_eject_usb_drive("E:\\")[1]
    assert "not connected" in platform_utils.safely_eject_usb_drive("Z:")[1]
    for nonsense in ("", "E", "EE:", "1:", "E:\\Music"):
        assert not platform_utils.safely_eject_usb_drive(nonsense)[0]
    eject.device = None
    assert "Safely Remove Hardware" in platform_utils.safely_eject_usb_drive("E:")[1]
    assert eject.requests == []


def test_the_usb_device_and_not_only_the_disk_is_removed() -> None:
    def parent_of(parent: Any, device: Any, _flags: int) -> int:
        parent._obj.value = device.value + 1
        return 0

    def refuse(_device: object, veto: Any, name: Any, _size: int, _flags: int) -> int:
        veto._obj.value, name.value = 6, "Explorer"
        return 23

    cfgmgr = MagicMock()
    cfgmgr.CM_Get_Parent.side_effect = parent_of
    cfgmgr.CM_Request_Device_EjectW.return_value = 0
    with patch.object(platform_utils.ctypes, "WinDLL", return_value=cfgmgr):
        assert platform_utils._request_device_eject(10) == (True, 0, "")
        assert cfgmgr.CM_Request_Device_EjectW.call_args.args[0].value == 11

        cfgmgr.CM_Request_Device_EjectW.side_effect = refuse
        assert platform_utils._request_device_eject(10) == (False, 6, "Explorer")

        cfgmgr.CM_Get_Parent.side_effect = None
        cfgmgr.CM_Get_Parent.return_value = 13
        assert platform_utils._request_device_eject(10) == (False, 0, "")


# --- Finding the disk behind a drive letter --------------------------------------------------------


class _Disks:
    """Two disks as SetupAPI lists them; drive E: is on the second one."""

    paths = (r"\\?\disk0", r"\\?\usb-disk1")
    numbers = {r"\\.\E:": 1, paths[0]: 0, paths[1]: 1}

    def __init__(self) -> None:
        self.open: list[str] = []
        self.kernel32 = MagicMock()
        self.kernel32.CreateFileW.side_effect = self._open
        self.kernel32.DeviceIoControl.side_effect = self._number
        self.setupapi = MagicMock()
        self.setupapi.SetupDiGetClassDevsW.return_value = 5
        self.setupapi.SetupDiEnumDeviceInterfaces.side_effect = self._enumerate
        self.setupapi.SetupDiGetDeviceInterfaceDetailW.side_effect = self._detail
        self.ole32 = MagicMock()
        self.ole32.CLSIDFromString.return_value = 0

    def library(self, name: str, **_options: object) -> MagicMock:
        found: MagicMock = getattr(self, name)
        return found

    def _open(self, path: str, access: int, *_rest: object) -> int | None:
        assert access == 0  # only asking about the device; its contents are not read or written
        if path not in self.numbers:
            return INVALID_HANDLE
        self.open.append(path)
        return 100 + self.numbers[path]

    def _number(self, handle: int, _code: int, _in: object, _size: int, out: Any, *_rest: object) -> int:
        out._obj.DeviceType, out._obj.DeviceNumber = 7, handle - 100
        return 1

    def _enumerate(self, _set: int, _device: object, _guid: object, index: int, interface: Any) -> int:
        interface._obj.Reserved = index + 1
        return int(index < len(self.paths))

    def _detail(self, _set: int, interface: Any, buffer: Any, _size: object, required: Any, device: Any) -> int:
        index = interface._obj.Reserved - 1
        text = (self.paths[index] + "\0").encode("utf-16-le")
        if buffer is None:
            required._obj.value = 4 + len(text)
            return 0
        ctypes.memmove(ctypes.addressof(buffer) + 4, text, len(text))
        device._obj.DevInst = 40 + index
        return 1


@pytest.fixture
def disks() -> Iterator[_Disks]:
    pc = _Disks()
    with patch.object(platform_utils.ctypes, "WinDLL", pc.library):
        yield pc


def test_the_disk_of_a_drive_letter_is_found(disks: _Disks) -> None:
    assert platform_utils._find_disk_devinst("E") == 41
    assert disks.kernel32.CloseHandle.call_count == len(disks.open) == 3  # an open handle would block the eject
    disks.setupapi.SetupDiDestroyDeviceInfoList.assert_called_once_with(5)


def test_no_disk_is_guessed_when_windows_does_not_know_it(disks: _Disks) -> None:
    assert platform_utils._find_disk_devinst("F") is None  # the letter cannot be opened
    with patch.object(disks, "paths", disks.paths[:1]):
        assert platform_utils._find_disk_devinst("E") is None  # no listed disk has its number
    disks.setupapi.SetupDiGetClassDevsW.return_value = INVALID_HANDLE
    assert platform_utils._find_disk_devinst("E") is None
    disks.ole32.CLSIDFromString.return_value = 1
    assert platform_utils._find_disk_devinst("E") is None
    disks.kernel32.DeviceIoControl.side_effect = None
    disks.kernel32.DeviceIoControl.return_value = 0
    assert platform_utils._get_storage_device_number(r"\\.\E:") is None


@pytest.mark.parametrize(("handle", "flushed"), [(9, 1), (INVALID_HANDLE, 0), (None, 0)])
def test_the_write_cache_is_flushed_and_the_drive_closed_again(handle: int | None, flushed: int) -> None:
    kernel32 = MagicMock()
    kernel32.CreateFileW.return_value = handle
    with patch.object(platform_utils.ctypes, "WinDLL", return_value=kernel32):
        platform_utils._flush_volume("E:")
    assert kernel32.CreateFileW.call_args.args[0] == r"\\.\E:"
    assert kernel32.FlushFileBuffers.call_count == kernel32.CloseHandle.call_count == flushed


@pytest.mark.parametrize(("bus", "is_usb"), [(7, True), (17, False)])  # 7 is USB, 17 is NVMe
def test_only_a_disk_on_the_usb_bus_counts_as_usb(bus: int, is_usb: bool) -> None:
    def answer(_h: int, _code: int, _q: object, _qs: int, out: Any, _os: int, returned: Any, _o: object) -> int:
        struct.pack_into("<I", out, 28, bus)
        returned._obj.value = 40
        return 1

    kernel32 = MagicMock()
    kernel32.CreateFileW.return_value = 9
    kernel32.DeviceIoControl.side_effect = answer
    with patch.object(platform_utils.ctypes, "windll", SimpleNamespace(kernel32=kernel32)):
        assert platform_utils._is_usb_bus_drive("E:\\") is is_usb
        kernel32.CloseHandle.assert_called_once_with(9)
        kernel32.DeviceIoControl.side_effect = OSError("gone")
        assert not platform_utils._is_usb_bus_drive("E:\\")
        kernel32.CreateFileW.return_value = -1
        assert not platform_utils._is_usb_bus_drive("E:\\")


def test_drives_that_cannot_be_listed_are_no_drives() -> None:
    kernel32 = MagicMock()
    kernel32.GetLogicalDrives.side_effect = OSError("broken")
    with patch.object(platform_utils.ctypes, "windll", SimpleNamespace(kernel32=kernel32)):
        assert platform_utils.list_removable_drives() == []


# --- Two copies of the app: events, windows, starting the new version -------------------------------


def _process(*polls: int | None) -> MagicMock:
    process = MagicMock()
    process.poll.side_effect = [*polls, *[polls[-1]] * 20]
    return process


@pytest.fixture
def event() -> Iterator[tuple[str, int]]:
    """A named event of this test alone."""
    name = f"Local\\UasTest-{uuid.uuid4().hex}"
    handle = platform_utils.create_named_event(name)
    assert handle
    yield name, handle
    platform_utils.close_handle(handle)


def test_the_new_version_can_tell_the_old_one_that_it_runs(event: tuple[str, int]) -> None:
    name, handle = event
    assert platform_utils.signal_named_event(name)
    assert platform_utils.wait_for_event_or_exit(handle, _process(None), 5) == "signaled"


def test_a_new_version_that_ends_or_hangs_is_noticed(event: tuple[str, int]) -> None:
    _name, handle = event
    assert platform_utils.wait_for_event_or_exit(handle, _process(1), 5) == "exited"
    assert platform_utils.wait_for_event_or_exit(handle, _process(None), 0.1) == "timeout"


def test_a_signal_just_before_the_end_still_counts(event: tuple[str, int]) -> None:
    name, handle = event
    process = MagicMock()

    def poll() -> int:
        platform_utils.signal_named_event(name)
        return 0

    process.poll.side_effect = poll
    assert platform_utils.wait_for_event_or_exit(handle, process, 5) == "signaled"


def test_nobody_waiting_for_the_signal_is_no_error() -> None:
    assert not platform_utils.signal_named_event(f"Local\\UasTest-{uuid.uuid4().hex}")
    platform_utils.close_handle(None)


class _Windows:
    """The windows on the screen: (handle, title, process id)."""

    def __init__(self, *windows: tuple[int, str, int]) -> None:
        self.windows = {handle: (title, pid) for handle, title, pid in windows}
        self.user32 = MagicMock()
        self.user32.EnumWindows.side_effect = lambda visit, _arg: all(visit(handle, 0) for handle in self.windows)
        self.user32.GetWindowTextLengthW.side_effect = lambda handle: len(self.windows[handle][0])
        self.user32.GetWindowTextW.side_effect = self._title
        self.user32.GetWindowThreadProcessId.side_effect = self._pid

    def _title(self, handle: int, buffer: Any, _size: int) -> None:
        buffer.value = self.windows[handle][0]

    def _pid(self, handle: int, pid: Any) -> None:
        pid._obj.value = self.windows[handle][1]


@pytest.mark.parametrize(("minimized", "show"), [(1, 9), (0, 5)])
def test_a_second_start_shows_the_window_that_is_open(minimized: int, show: int) -> None:
    title = "Ultimate Audio Studio v"
    other = os.getpid() + 1
    screen = _Windows((1, "", other), (2, "Notepad", other), (3, title + "1", os.getpid()), (4, title + "1", other))
    screen.user32.IsIconic.return_value = minimized
    with patch.object(platform_utils.ctypes, "windll", SimpleNamespace(user32=screen.user32)):
        assert platform_utils.activate_existing_window(title)
        screen.user32.ShowWindow.assert_called_once_with(4, show)
        screen.user32.SetForegroundWindow.assert_called_once_with(4)

        assert not platform_utils.activate_existing_window("Something else")
        screen.user32.EnumWindows.side_effect = OSError("no desktop")
        assert not platform_utils.activate_existing_window(title)


def test_the_new_version_starts_visibly_and_without_the_old_ones_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "old.exe")
    with patch.object(platform_utils, "_orig_popen") as popen:
        assert platform_utils.launch_update_process("new.exe") is popen.return_value
    assert popen.call_args.args == (["new.exe"],)
    assert "_PYI_ARCHIVE_FILE" not in popen.call_args.kwargs["env"]
    assert popen.call_args.kwargs["creationflags"] & subprocess.DETACHED_PROCESS
    assert "startupinfo" not in popen.call_args.kwargs  # the silencing wrapper would hide the window


def test_starting_the_app_falls_back_when_windows_refuses(tmp_path: Path) -> None:
    exe = tmp_path / "app.exe"
    with pytest.raises(FileNotFoundError):
        platform_utils.launch_detached_gui(str(exe))
    exe.write_bytes(b"MZ")
    with (
        patch.object(platform_utils.os, "startfile", side_effect=OSError("blocked")),
        patch.object(platform_utils, "_orig_popen") as popen,
    ):
        assert platform_utils.launch_detached_gui(str(exe))
    assert popen.call_args.args == ([str(exe)],)


# --- Files, folders and sleep ------------------------------------------------------------------------


def test_hiding_a_file_keeps_its_other_marks(tmp_path: Path) -> None:
    song = tmp_path / "song.bak"
    assert not platform_utils.set_hidden(song, True)  # there is no such file
    assert not platform_utils.is_hidden(song)
    song.write_bytes(b"x")
    song.chmod(0o444)
    assert platform_utils.set_hidden(song, True)
    assert platform_utils.is_hidden(song)
    assert platform_utils.set_hidden(song, False)
    assert not platform_utils.is_hidden(song)
    assert not os.access(song, os.W_OK)
    song.chmod(0o666)


def test_the_pc_stays_awake_only_while_it_must(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel32 = MagicMock()
    monkeypatch.setattr(platform_utils, "_keep_awake_active", False)
    with patch.object(platform_utils.ctypes, "windll", SimpleNamespace(kernel32=kernel32)):
        kernel32.SetThreadExecutionState.return_value = 0  # refused: tried again next time
        platform_utils.set_keep_awake(True)
        kernel32.SetThreadExecutionState.return_value = 1
        for active in (True, True, False, False):
            platform_utils.set_keep_awake(active)
    calls = [call.args[0] for call in kernel32.SetThreadExecutionState.call_args_list]
    assert calls == [0x80000001, 0x80000001, 0x80000000]


def test_the_desktop_is_found_even_when_windows_does_not_say(tmp_path: Path) -> None:
    shell32 = MagicMock()
    shell32.SHGetFolderPathW.return_value = 1
    with (
        patch.object(platform_utils.ctypes, "windll", SimpleNamespace(shell32=shell32)),
        patch.object(platform_utils.os.path, "expanduser", return_value=str(tmp_path)),
    ):
        plain, onedrive = tmp_path / "Desktop", tmp_path / "OneDrive" / "Desktop"
        assert platform_utils.get_desktop_dir() == str(plain)
        onedrive.mkdir(parents=True)
        assert platform_utils.get_desktop_dir() == str(onedrive)
        plain.mkdir()
        assert platform_utils.get_desktop_dir() == str(plain)
        shell32.SHGetFolderPathW.side_effect = OSError("no shell")
        assert platform_utils.get_desktop_dir() == str(plain)


def test_a_process_that_cannot_be_stopped_is_admitted() -> None:
    process = MagicMock(pid=0)
    process.poll.return_value = None
    process.wait.side_effect = subprocess.TimeoutExpired("x", 1)
    with patch.object(platform_utils.subprocess, "run", side_effect=OSError("no taskkill")):
        assert not platform_utils.kill_process_tree(process, timeout_sec=0.2)
    process.kill.assert_called_once()
