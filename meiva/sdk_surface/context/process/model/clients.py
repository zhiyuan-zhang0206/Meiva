# meiva:link meiva/sdk_surface/context/process/model/docs/clients.md
from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import Never

from base.host.boundary.untyped import object_of
from base.log import guard_default_logging, logger

__all__ = ["ClientSet"]


def _reject_builder_result(factory: type[object], client: object, *, already_cached: bool) -> Never:
    error = TypeError(f"builder for {factory.__qualname__} returned {type(client).__qualname__}")
    if already_cached:
        raise error
    try:
        close = object_of(getattr, client, "close", None)
        if callable(close):
            object_of(close)
    except Exception as cleanup_error:
        raise error from cleanup_error
    raise error


class ClientSet:
    """The lazily-built clients of one context (see the module docstring)."""

    def __init__(
        self,
        *,
        factories: Mapping[type[object], Callable[[], object]] | None = None,
    ) -> None:
        """`factories` maps an SDK client class to its configured zero-argument builder.
        The builder must return an instance of that class."""
        guard_default_logging()
        self._lock = threading.RLock()
        self._factories = dict(factories) if factories is not None else {}
        self._made: dict[Callable[..., object], object] = {}

    # ── the SDK layer's own clients ──────────────────────────────────────

    def get[T](self, factory: Callable[..., T]) -> T:
        """Build once per factory key and close the result with the set.

        A configured builder supplies constructor inputs for a class key.
        Reject a mismatched result before caching. Only new results are
        eligible for cleanup on rejection.
        """
        with self._lock:
            if factory not in self._made:
                if (
                    isinstance(factory, type)
                    and (builder := self._factories.get(factory)) is not None
                ):
                    client = builder()
                    if not isinstance(client, factory):
                        already_cached = any(cached is client for cached in self._made.values())
                        _reject_builder_result(factory, client, already_cached=already_cached)
                else:
                    client = factory()
                self._made[factory] = client
            return self._made[factory]  # type: ignore[return-value]

    # ── release ──────────────────────────────────────────────────────────

    def close(self) -> None:
        """Close every constructed client; one failing close does not stop the rest."""
        with self._lock:
            owned: list[object] = list(reversed(self._made.values()))
            self._made.clear()
        for client in owned:
            close = getattr(client, "close", None)
            if close is None:
                continue
            try:
                close()
            except Exception:
                logger.opt(exception=True).warning(
                    "[clients] closing {} failed; the rest are still closed", type(client).__name__
                )
