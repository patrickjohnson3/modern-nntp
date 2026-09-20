"""Bounded thread coordination for cancellation tests using real transports."""

import threading
from collections.abc import Callable
from typing import Generic, TypeVar, cast

from tests._socket_helpers import TEST_SOCKET_TIMEOUT

T = TypeVar("T")


class Worker(Generic[T]):
    """Run one operation, retaining its result or exception for the test thread."""

    def __init__(self, operation: Callable[[], T]) -> None:
        self.done = threading.Event()
        self._value: T | None = None
        self._error: BaseException | None = None

        def run() -> None:
            try:
                self._value = operation()
            except BaseException as exc:  # noqa: BLE001 -- re-raised by the test thread.
                self._error = exc
            finally:
                self.done.set()

        self.thread = threading.Thread(target=run)
        self.thread.start()

    def join(self, timeout: float = TEST_SOCKET_TIMEOUT) -> T:
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "operation did not stop after interruption"
        if self._error is not None:
            raise self._error
        return cast(T, self._value)

    def error(self, timeout: float = TEST_SOCKET_TIMEOUT) -> BaseException:
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "operation did not stop after interruption"
        assert self._error is not None, "interrupted operation unexpectedly succeeded"
        return self._error


class Pause:
    """Expose a specific operation boundary without replacing its behavior."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self) -> None:
        self.entered.set()
        assert self.release.wait(TEST_SOCKET_TIMEOUT), "test did not release operation"

    def wait(self) -> None:
        assert self.entered.wait(TEST_SOCKET_TIMEOUT), "operation did not reach boundary"
