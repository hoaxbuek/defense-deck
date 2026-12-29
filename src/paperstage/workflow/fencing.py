from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable


class LeaseLostError(RuntimeError):
    """The current job no longer owns its lease; side effects must stop."""


_write_guard: ContextVar[Callable[[], None] | None] = ContextVar(
    "paperstage_write_guard", default=None
)


def check_write_guard() -> None:
    guard = _write_guard.get()
    if guard is not None:
        guard()


@contextmanager
def guarded_writes(guard: Callable[[], None]):
    token = _write_guard.set(guard)
    try:
        yield
    finally:
        _write_guard.reset(token)
