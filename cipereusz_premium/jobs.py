"""Co bot robi w tle: zadania w toku i ostatnio skonczone, do komendy /admin status."""

from __future__ import annotations

import functools
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterator

# krocej trwaja tylko puste przebiegi, np. gdy nie ma czego liczyc
_WORTH_SECONDS = 1.0


@dataclass(slots=True)
class Done:
    name: str
    at: float
    seconds: float
    error: str = ""


class Jobs:
    def __init__(self) -> None:
        self._running: dict[int, tuple[str, float]] = {}
        self._next_id = 0
        self.done: deque[Done] = deque(maxlen=30)

    @contextmanager
    def track(self, name: str) -> Iterator[None]:
        self._next_id += 1
        job_id, started, error = self._next_id, time.time(), ""
        self._running[job_id] = (name, started)
        try:
            yield
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            del self._running[job_id]
            now = time.time()
            if error or now - started >= _WORTH_SECONDS:
                self.done.append(Done(name, now, now - started, error))

    def running(self) -> list[tuple[str, float]]:
        """Nazwa i czas rozpoczecia, od najstarszego."""
        return list(self._running.values())


def tracked(name: str) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Dekorator metody bota: zadanie widac w /admin status, dopoki trwa."""
    def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(func)
        async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            with self.jobs.track(name):
                return await func(self, *args, **kwargs)

        return wrapper

    return decorator
