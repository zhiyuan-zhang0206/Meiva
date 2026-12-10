# meiva:link base/daemon/docs/daemon.md

import logging
from collections.abc import Generator
from contextlib import contextmanager

import psycopg

_log = logging.getLogger(__name__)

INFRASTRUCTURE_ERRORS: tuple[type[Exception], ...] = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
)


@contextmanager
def isolated_item(loop: str, item: str) -> Generator[None]:
    try:
        yield
    except INFRASTRUCTURE_ERRORS:
        raise
    except Exception as exc:
        _log.warning(
            "[%s] %s skipped this pass: %s: %s", loop, item, type(exc).__name__, exc, exc_info=exc
        )
