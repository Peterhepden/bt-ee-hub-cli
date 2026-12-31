from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any


class Clock:
    """The ``time`` module as one module of hubctl sees it, with its own sleep and clock.

    Give it to that module only: ``monkeypatch.setattr("hubctl.cli.time", Clock())``.
    Changing ``time.sleep`` or ``time.monotonic`` themselves changes them for every
    thread, the fake broker's too, which then waits for a moment that never comes.
    """

    def __init__(
        self,
        sleep: Callable[[float], Any] = lambda seconds: None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sleep = sleep
        self.monotonic = monotonic

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def ticking() -> Clock:
    """A clock that stands still except while the code under test sleeps."""
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    return Clock(sleep=sleep, monotonic=lambda: now[0])
