# meiva:link base/daemon/docs/daemon.md

import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from typing_extensions import TypeIs

_log = logging.getLogger(__name__)

INFRASTRUCTURE_ERRORS: tuple[type[Exception], ...] = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
)


def _is_exception_group(error: BaseException) -> TypeIs[BaseExceptionGroup[BaseException]]:
    return isinstance(error, BaseExceptionGroup)


def has_infrastructure_error(error: BaseException) -> bool:
    if _is_exception_group(error):
        return error.subgroup(INFRASTRUCTURE_ERRORS) is not None
    return isinstance(error, INFRASTRUCTURE_ERRORS)


@dataclass(frozen=True)
class PendingAge:
    age_seconds: float


@dataclass
class KeysetScan[Key]:
    after: Key | None = None
    high: Key | None = None
    oldest_pending_age_seconds: float = 0
    skipped: int = 0
    next_report_at: float = 0

    def advance(self, keys: Sequence[Key], limit: int) -> None:
        if len(keys) < limit or not keys or keys[-1] == self.high:
            self.after = self.high = None
        else:
            self.after = keys[-1]

    def skip(self) -> None:
        self.skipped += 1


@contextmanager
def isolated_item(
    loop: str, item: str, *, on_skip: Callable[[], None] | None = None
) -> Generator[None]:
    try:
        yield
    except Exception as exc:
        if has_infrastructure_error(exc):
            raise
        _log.warning(
            "[%s] %s skipped this pass: %s: %s", loop, item, type(exc).__name__, exc, exc_info=exc
        )
        if on_skip is not None:
            on_skip()
