# meiva:link base/agents/context/docs/clients.md
from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Never

from base.host.boundary.untyped import object_of
from base.log import guard_default_logging, logger

__all__ = ["ClientSet"]

if TYPE_CHECKING:
    import httpx

    from base.telemetry.delivery.pipeline import EventPipeline
    from base.telemetry.delivery.receipts import DrainResult


# The gateway client by name, for SDK modules on the `import meiva` path that must not import httpx.
type GatewayHandle = httpx.Client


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
        gateway_url: str | Callable[[], str] | None = None,
        gateway: Callable[[str], httpx.Client] | None = None,
        factories: Mapping[type[object], Callable[[], object]] | None = None,
        pipeline_factory: Callable[[], EventPipeline] | None = None,
    ) -> None:
        """`factories` maps an SDK client class to its configured zero-argument builder.
        The builder must return an instance of that class."""
        guard_default_logging()
        self._gateway_url = gateway_url
        self._gateway_factory = gateway
        self._lock = threading.RLock()
        self._gateway: httpx.Client | None = None
        self._factories = dict(factories) if factories is not None else {}
        self._made: dict[Callable[..., object], object] = {}
        self._pipeline_factory = pipeline_factory
        self._event_pipeline: EventPipeline | None = None

    # ── the three base clients ───────────────────────────────────────────

    @property
    def gateway_url(self) -> str:
        """The explicitly supplied endpoint, resolved once on first use."""
        with self._lock:
            if self._gateway_url is None:
                raise RuntimeError("this context has no gateway endpoint")
            if callable(self._gateway_url):
                self._gateway_url = self._gateway_url()
            return self._gateway_url

    @property
    def gateway(self) -> httpx.Client:
        """The HTTP client for the gateway API, with this machine's bearer when it has one."""
        with self._lock:
            if self._gateway is None:
                self._gateway = self._build_gateway()
            return self._gateway

    def with_gateway(self, builder: Callable[[str], httpx.Client]) -> ClientSet:
        # meiva:link base/agents/context/docs/clients.md
        return ClientSet(
            gateway_url=self._gateway_url,
            gateway=builder,
            factories=self._factories,
            pipeline_factory=self._pipeline_factory,
        )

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

    def event_pipeline(self) -> EventPipeline:
        """Construct this owner's event writer only when its producer needs enqueue.

        A constructed writer is returned without taking the set lock. This is the
        producer behind the loguru event sink, which runs on whichever thread logs;
        that thread can be the one building the eager config chain (the timezone
        warning is logged from inside it) while the SDK thread holds the set lock in
        `gateway`, waiting for that same build to finish. Taking the lock here would
        make the two wait on each other until the config wait bound expired."""
        pipeline = self._event_pipeline
        if pipeline is not None:
            return pipeline
        with self._lock:
            if self._event_pipeline is None:
                if self._pipeline_factory is None:
                    from base.telemetry.emitter import NoPipelineFactoryError

                    raise NoPipelineFactoryError("this context has no event pipeline factory")
                self._event_pipeline = self._pipeline_factory()
            return self._event_pipeline

    # meiva:note
    # Return this set's lazy event-pipeline producer when no process pipeline is bound.
    # meiva:link base/agents/context/docs/clients.md
    def event_producer(self) -> Callable[[], EventPipeline] | None:
        from base.telemetry.emitter import pipeline_bound

        if pipeline_bound():
            return None
        if self._event_pipeline is not None or self._pipeline_factory is not None:
            return self.event_pipeline
        return None

    def sync_events(self, timeout: float = 5.0) -> DrainResult:
        """Observe this owner's constructed writer without creating one during flush."""
        from base.telemetry.delivery.receipts import DrainPhase, DrainResult, DrainStatus

        with self._lock:
            pipeline = self._event_pipeline
        if pipeline is None:
            return DrainResult(DrainStatus.COMPLETED, DrainPhase.DRAIN)
        return pipeline.sync(timeout=timeout)

    def finalize_events(self) -> None:
        """Finalize this owner's constructed exporter without creating a cold pipeline."""
        with self._lock:
            pipeline = self._event_pipeline
        if pipeline is not None:
            pipeline.finalize_exports()

    def exports_deferred(self) -> bool | None:
        """Read an existing pipeline's export posture; a cold owner stays cold."""
        with self._lock:
            pipeline = self._event_pipeline
        return None if pipeline is None else bool(pipeline.exports_deferred())

    # ── release ──────────────────────────────────────────────────────────

    def close(self, *, pipeline_timeout: float = 5.0) -> None:
        """Close constructed resources; retain a writer with unfinished or failed stop.

        Pipeline failure never prevents closing other clients. The original worker
        error propagates after that cleanup and remains available to repeated stop.
        A cold owner does not call its pipeline factory during close.
        """
        with self._lock:
            owned: list[object] = list(reversed(self._made.values()))
            self._made.clear()
            if self._gateway is not None:
                owned.append(self._gateway)
            self._gateway = None
        primary: BaseException | None = None
        with self._lock:
            pipeline = self._event_pipeline
        if pipeline is not None:
            from base.telemetry.delivery.receipts import DrainStatus

            try:
                result = pipeline.stop(timeout=pipeline_timeout)
                if result.status is DrainStatus.COMPLETED:
                    with self._lock:
                        if self._event_pipeline is pipeline:
                            self._event_pipeline = None
            except BaseException as exc:
                primary = exc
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

        if primary is not None:
            raise primary

    # ── builders ─────────────────────────────────────────────────────────

    def _build_gateway(self) -> httpx.Client:
        if self._gateway_factory is None:
            raise RuntimeError("this context has no gateway client factory")
        return self._gateway_factory(self.gateway_url)
