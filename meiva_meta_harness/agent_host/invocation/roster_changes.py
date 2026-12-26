"""Something the user's Agent list is built from has changed.

A change on disk is heard from `base.db.sqlite.commit_signal`, which misses none. What the
list also reads from memory is kept in the containers here, which report their own writes, and
in the few objects that call `mark` themselves. Time is the third source: the reader arms a
timer for what expires (`roster_feed`)."""

from collections.abc import (
    Callable,
    Generator,
    Iterable,
    Iterator,
    MutableSet,
    Sequence,
)
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Self, overload, override

from base.db.sqlite.commit_signal import on_commit


class Changes:
    """Counts changes and tells whoever listens. Safe from any thread."""

    def __init__(self) -> None:
        self._seq = 0
        self._schedule_runtime_seq = 0
        self._lock = Lock()
        self._listeners: set[Callable[[], None]] = set()
        # The count at the last change of each database since `_heard_from`, by its path.
        self._databases: dict[str, int] = {}
        self._heard_from: int | None = None

    @property
    def seq(self) -> int:
        """How many changes there have been: a list read at `seq` shows all of them."""
        return self._seq

    def version(self, database: str) -> int | None:
        """Differs after every change of `database`; None while commits are not heard. Taken
        before a read, it tells whether what was read is still current."""
        with self._lock:
            return self._databases.get(database, self._heard_from)

    def heard_from(self) -> int | None:
        """The baseline version assigned to databases unchanged since `hear_commits` began."""
        with self._lock:
            return self._heard_from

    def versions(self, databases: Sequence[str]) -> list[int | None]:
        """`version` for each path in `databases`, read under one lock."""
        with self._lock:
            return [self._databases.get(database, self._heard_from) for database in databases]

    def mark(self, database: Path | None = None) -> None:
        """`database` names the file that changed, for a change that is one of a file."""
        self._mark(database, schedule_runtime=False)

    @property
    def schedule_runtime_seq(self) -> int:
        """The last running or paused transition, including those with no database commit."""
        return self._schedule_runtime_seq

    def mark_schedule_runtime(self) -> None:
        self._mark(None, schedule_runtime=True)

    def _mark(self, database: Path | None, *, schedule_runtime: bool) -> None:
        with self._lock:
            self._seq += 1
            if schedule_runtime:
                self._schedule_runtime_seq = self._seq
            if database is not None:
                self._databases[str(database)] = self._seq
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
                self.mark(database)

        with on_commit(committed):
            with self._lock:
                self._seq += 1
                self._databases, self._heard_from = {}, self._seq
            try:
                yield
            finally:
                with self._lock:
                    self._databases, self._heard_from = {}, None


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


class WatchedSet[T](MutableSet[T]):
    """A set that reports every write."""

    def __init__(self, changed: Callable[[], None], initial: Iterable[T] = ()) -> None:
        self._items = set(initial)
        self._changed = changed

    @override
    def __contains__(self, element: object) -> bool:
        return element in self._items

    @override
    def __iter__(self) -> Iterator[T]:
        return iter(self._items)

    @override
    def __len__(self) -> int:
        return len(self._items)

    @override
    def add(self, value: T) -> None:
        self._items.add(value)
        self._changed()

    @override
    def discard(self, value: T) -> None:
        if value in self._items:
            self._items.discard(value)
            self._changed()
