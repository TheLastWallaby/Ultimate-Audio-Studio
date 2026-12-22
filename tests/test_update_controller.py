"""When updates are looked for, downloaded and offered. No test asks GitHub anything."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.controllers import update_controller
from app.controllers.update_controller import UpdateController
from app.models import ReleaseInfo
from app.services.updater import PendingUpdate


def _release(tag: str = "v9.9.9") -> ReleaseInfo:
    return ReleaseInfo(tag, tag, "", "", 1, "App.exe", 1, "", "", "")


PENDING = PendingUpdate("v9.9.9", Path("App.exe"), "0" * 64)


class _Worker:
    """Stands in for the worker pool: keeps the work until the test runs it."""

    def __init__(self) -> None:
        self.waiting: list[Callable[[], None]] = []

    def submit_task(self, work: Callable[[], None]) -> None:
        self.waiting.append(work)

    def run(self) -> None:
        while self.waiting:
            self.waiting.pop(0)()


@pytest.fixture
def worker() -> Iterator[_Worker]:
    pool = _Worker()
    with patch.object(update_controller, "task_mgr", pool):
        yield pool


@pytest.fixture
def github() -> Iterator[MagicMock]:
    """The answer of the update check: (newer release found, release, error)."""
    with patch.object(update_controller, "check_latest_release", return_value=(False, None, None)) as check:
        yield check


def test_launch_check_reports_a_newer_release(worker: _Worker, github: MagicMock) -> None:
    ctrl = UpdateController(None)
    found: list[ReleaseInfo] = []
    github.return_value = (True, _release(), None)

    ctrl.check_on_launch(found.append)
    github.assert_not_called()  # the window is not held up: a worker asks

    worker.run()
    assert found == [_release()]
    assert ctrl.available_update == _release()


@pytest.mark.parametrize("answer", [(False, None, None), (False, None, "Update check error: offline")])
def test_launch_check_stays_silent_otherwise(worker: _Worker, github: MagicMock, answer: object) -> None:
    ctrl = UpdateController(None)
    found: list[ReleaseInfo] = []
    github.return_value = answer
    ctrl.check_on_launch(found.append)
    worker.run()
    assert found == []
    assert ctrl.available_update is None


def test_launch_check_survives_an_unexpected_error(worker: _Worker, github: MagicMock) -> None:
    github.side_effect = RuntimeError("boom")
    ctrl = UpdateController(None)
    ctrl.check_on_launch(None)
    worker.run()
    assert ctrl.available_update is None


@pytest.mark.parametrize(
    "answer", [(True, _release(), None), (False, None, None), (False, None, "Update check error: offline")]
)
def test_manual_check_always_answers(
    worker: _Worker, github: MagicMock, answer: tuple[bool, ReleaseInfo | None, str | None]
) -> None:
    ctrl = UpdateController(None)
    answers: list[tuple[bool, ReleaseInfo | None, str | None]] = []
    github.return_value = answer

    ctrl.check_manual(lambda *result: answers.append(result))
    ctrl.check_manual(lambda *result: answers.append(result))  # an impatient second click
    assert ctrl.is_checking_manual
    worker.run()

    assert answers == [answer]
    assert ctrl.available_update == answer[1]
    assert not ctrl.is_checking_manual
    ctrl.check_manual(None)  # and the button works again
    worker.run()
    assert github.call_count == 2


def test_only_the_packaged_app_updates_itself_and_not_to_a_release_that_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctrl = UpdateController(None)
    with patch.object(update_controller, "failed_update_tag", return_value="v9.9.8"):
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        assert not ctrl.should_stage_automatically(_release())
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        assert ctrl.should_stage_automatically(_release())
        assert not ctrl.should_stage_automatically(_release("v9.9.8"))


def test_a_downloaded_update_is_remembered(worker: _Worker) -> None:
    ctrl = UpdateController(None)
    results: list[tuple[PendingUpdate | None, str]] = []
    with patch.object(update_controller, "stage_update", return_value=(PENDING, "")) as stage:
        ctrl.stage_in_background(_release(), lambda *result: results.append(result))
        ctrl.stage_in_background(_release(), lambda *result: results.append(result))  # one download is enough
        worker.run()
    stage.assert_called_once()
    assert results == [(PENDING, "")]
    assert ctrl.pending_update == PENDING


@pytest.mark.parametrize("raises", [True, False])
def test_a_failed_download_is_reported_and_can_be_repeated(worker: _Worker, raises: bool) -> None:
    ctrl = UpdateController(None)
    results: list[tuple[PendingUpdate | None, str]] = []
    failure = {"side_effect": OSError("disk full")} if raises else {"return_value": (None, "disk full")}
    with patch.object(update_controller, "stage_update", **failure) as stage:
        for _attempt in range(2):
            ctrl.stage_in_background(_release(), lambda *result: results.append(result))
            worker.run()
    assert results == [(None, "disk full")] * 2
    assert stage.call_count == 2
    assert ctrl.pending_update is None


def test_closing_the_app_stops_the_download(worker: _Worker) -> None:
    ctrl = UpdateController(None)
    stopped: list[bool] = []

    def _stage(_release: ReleaseInfo, cancel_event: object) -> tuple[None, str]:
        stopped.append(cancel_event.is_set())  # type: ignore[attr-defined]
        return None, "stopped"

    with patch.object(update_controller, "stage_update", _stage):
        ctrl.stage_in_background(_release(), lambda *_result: None)
        ctrl.cancel_staging()
        worker.run()
    assert stopped == [True]


def test_the_dialog_gets_the_download_only_when_it_is_of_the_same_release() -> None:
    app = SimpleNamespace(busy_reason=lambda: None, prepare_for_restart=lambda: None)
    ctrl = UpdateController(app)
    window = MagicMock()
    with patch("app.ui.update_dialog.UpdateDialog") as dialog:
        ctrl.open_dialog(window)  # nothing is known about an update
        dialog.assert_not_called()

        ctrl.available_update, ctrl.pending_update = _release(), PENDING
        ctrl.open_dialog(window)
        assert dialog.call_args.args == (window, _release())
        assert dialog.call_args.kwargs["pending"] is PENDING
        assert dialog.call_args.kwargs["busy_reason_fn"] is app.busy_reason

        ctrl.open_dialog(window, _release("v10.0.0"))
        assert dialog.call_args.kwargs["pending"] is None

        dialog.side_effect = RuntimeError("no window")
        ctrl.open_dialog(window)  # logged; the app goes on
