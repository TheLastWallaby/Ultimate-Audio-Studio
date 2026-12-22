"""Do the same slow step for several songs at once, handing the results over in order."""

from __future__ import annotations

import concurrent.futures
import os
import threading
from collections.abc import Callable, Generator, Sequence
from typing import TypeVar

from app.core.process_utils import CancelToken

T = TypeVar("T")
R = TypeVar("R")

# More at once brings little on the PCs this runs on, and every FFmpeg needs memory and disk time.
_MAX_AT_ONCE = 4


def encoders_at_once() -> int:
    """How many songs to encode at the same time: half the processor, so the window stays quick."""
    return max(1, min(_MAX_AT_ONCE, (os.cpu_count() or 2) // 2))


class _Halt:
    """Set when the results are no longer wanted, or when the job itself is stopped."""

    def __init__(self, stopping: Callable[[], bool]) -> None:
        self._stopping = stopping
        self._closed = threading.Event()

    def close(self) -> None:
        self._closed.set()

    def is_set(self) -> bool:
        return self._closed.is_set() or self._stopping()


def in_order(
    work: Callable[[T, CancelToken], R], items: Sequence[T], at_once: int, stopping: Callable[[], bool]
) -> Generator[concurrent.futures.Future[R], None, None]:
    """Run ``work(item, token)`` for ``at_once`` items at a time and yield the finished futures in order.

    Close the generator (``contextlib.closing``) as soon as no more results are needed: that sets
    every token, drops the items not started yet and waits for the running ones, so nothing still
    writes into a folder that is about to be removed. ``stopping`` sets the tokens too.

    The threads are its own: a job in the shared pool that waited there for more jobs could find
    every thread of the pool taken by jobs that wait the same way.
    """
    token = _Halt(stopping)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, at_once), thread_name_prefix="UAS_Encode")
    try:
        futures = [pool.submit(work, item, token) for item in items]
        for future in futures:
            concurrent.futures.wait([future])
            yield future
    finally:
        token.close()
        pool.shutdown(wait=True, cancel_futures=True)
