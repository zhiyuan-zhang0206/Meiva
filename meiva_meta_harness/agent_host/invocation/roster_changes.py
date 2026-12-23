"""Something the user's Agent list is built from has changed.

A change on disk is heard from `base.db.sqlite.commit_signal`, which misses none. What the
list also reads from memory is kept in the containers here, which report their own writes, and
in the few objects that call `mark` themselves. Time is the third source: the reader arms a
timer for what expires (`roster_feed`)."""

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Self, overload, override

from base.db.sqlite.commit_signal import on_commit


class Changes:
    """Counts changes and tells whoever listens. Safe from any thread."""

    def __init__(self) -> None:
        self._seq = 0
        self._lock = Lock()
        self._listeners: set[Callable[[], None]] = set()

    @property
    def seq(self) -> int:
        """How many changes there have been: a list read at `seq` shows all of them."""
        return self._seq

    def mark(self) -> None:
        with self._lock:
            self._seq += 1
            listeners = tuple(self._listeners)
        for listener in listeners:
            listener()

    @contextmanager
    def listen(self, listener: Callable[[], None]) -> Generator[None]:
        """`listener` must return at once and not raise."""
        with self._lock:
            self._listeners.add(listener)
        try:
            yield
        finally:
            with self._lock:
                self._listeners.discard(listener)

    @contextmanager
    def hear_commits(self, state: Path) -> Generator[None]:
        """Count every database commit below the Host's `state` directory."""

        def committed(database: Path) -> None:
            if database.is_relative_to(state):
                self.mark()

        with on_commit(committed):
            yield


class WatchedDict[K, V](dict[K, V]):
    """A dict that reports every write, so no writer has to remember to."""

    def __init__(self, changed: Callable[[], None], initial: Iterable[tuple[K, V]] = ()) -> None:
        super().__init__(initial)
        self._changed = changed

    @override
    def __setitem__(self, key: K, value: V) -> None:
        super().__setitem__(key, value)
        self._changed()

    @override
    def __delitem__(self, key: K) -> None:
        super().__delitem__(key)
        self._changed()

    @overload
    def pop(self, key: K, /) -> V: ...
    @overload
    def pop(self, key: K, default: V, /) -> V: ...
    @overload
    def pop[D](self, key: K, default: D, /) -> V | D: ...
    @override
    def pop(self, key: K, *default: object) -> object:  # pyright: ignore[reportIncompatibleMethodOverride]
        value: object = super().pop(key, *default)  # pyright: ignore[reportCallIssue, reportArgumentType, reportUnknownVariableType]
        self._changed()
        return value

    @override
    def popitem(self) -> tuple[K, V]:
        item = super().popitem()
        self._changed()
        return item

    @override
    def clear(self) -> None:
        super().clear()
        self._changed()

    @override
    def setdefault(self, key: K, default: V, /) -> V:
        value = super().setdefault(key, default)
        self._changed()
        return value

    @override
    def update(self, *args: Iterable[tuple[K, V]], **kwargs: V) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        super().update(*args, **kwargs)  # pyright: ignore[reportCallIssue, reportArgumentType]
        self._changed()

    @override
    def __ior__(self, other: object) -> Self:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.update(other)  # pyright: ignore[reportArgumentType]
        return self


class WatchedSet[T](set[T]):
    """A set that reports every write."""

    def __init__(self, changed: Callable[[], None], initial: Iterable[T] = ()) -> None:
        super().__init__(initial)
        self._changed = changed

    @override
    def add(self, element: T, /) -> None:
        super().add(element)
        self._changed()

    @override
    def discard(self, element: T, /) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        if element in self:
            super().discard(element)
            self._changed()

    @override
    def remove(self, element: T, /) -> None:
        super().remove(element)
        self._changed()

    @override
    def pop(self) -> T:
        element = super().pop()
        self._changed()
        return element

    @override
    def clear(self) -> None:
        super().clear()
        self._changed()

    @override
    def update(self, *others: Iterable[T]) -> None:
        super().update(*others)
        self._changed()

    @override
    def difference_update(self, *others: Iterable[object]) -> None:
        super().difference_update(*others)
        self._changed()

    @override
    def intersection_update(self, *others: Iterable[object]) -> None:
        super().intersection_update(*others)
        self._changed()

    @override
    def __ior__(self, value: object, /) -> Self:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.update(value)  # pyright: ignore[reportArgumentType]
        return self

    @override
    def __isub__(self, value: object, /) -> Self:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.difference_update(value)  # pyright: ignore[reportArgumentType]
        return self

    @override
    def __iand__(self, value: object, /) -> Self:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.intersection_update(value)  # pyright: ignore[reportArgumentType]
        return self
