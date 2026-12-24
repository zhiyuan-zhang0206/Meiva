"""Who hears that a transaction of this process changed a database."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path

type CommitListener = Callable[[Path], None]

# Module-wide on purpose. `schema.py` alone opens SQLite for writing (the `sqlite-connect-owners`
# lint), so a listener here hears every change in this process, including ones written later. A
# callback passed in at each write site would miss whichever site forgot it.
_listeners: set[CommitListener] = set()


@contextmanager
def on_commit(listener: CommitListener) -> Generator[None]:
    """Call `listener` with the database path after each commit that changed a row or the schema, on
    the thread that committed. It must return at once and not raise."""
    _listeners.add(listener)
    try:
        yield
    finally:
        _listeners.discard(listener)


def committed(database: Path) -> None:
    for listener in tuple(_listeners):
        listener(database)
