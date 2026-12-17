from __future__ import annotations

import asyncio
import logging
import os
import random
import signal
import sys
from collections.abc import Callable, Sequence

import uvicorn

from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_boot
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.daemon.shutdown import cancel_and_drain, install_graceful_shutdown
from base.host.exit_codes import hard_exit as _hard_exit
from base.native_process.loaded_commit import LoadedCommit
from base.paths import meiva_home
from base.telemetry.delivery.receipts import DrainStatus
from base.telemetry.pipeline_build import build_pipeline
from base.telemetry.process_logging import init_gateway_process
from services.derived.memory_indexer.embeddings.factory import get_descriptor
from services.derived.memory_search.app import build_app
from services.derived.memory_search.cli import parse_explicit_config
from services.derived.memory_search.config import MemorySearchConfig
from services.derived.memory_search.store import MemoryStore
from services.pidfile import acquire_pidfile, pidfile_holds_daemon, remove_pidfile

_log = logging.getLogger("services.derived.memory_search.daemon")


# meiva:note
# The process's random generator, built once at its entry: the event pipeline mints its
# `service.instance.id` from it, and an identifier is not a secret, so it is a plain
# `random.Random`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


def memory_search_config(*, config: ConfigBoot) -> MemorySearchConfig:
    """The composition root: the one place this package reads its configuration owner."""
    return MemorySearchConfig(
        memory_search_pidfile=config.view.services.memory_search_pidfile,
        memory_search_data_dir=config.view.services.memory_search_data_dir,
        memory_search_port=config.view.services.memory_search_port,
        memory_search_max_batch_rows=config.view.services.memory_search_max_batch_rows,
        embedding_name=config.view.services.embedding_backend,
        embedding_revision=config.view.services.embeddinggemma_revision,
    )


def _is_running(config: MemorySearchConfig) -> bool:
    return pidfile_holds_daemon(
        config.memory_search_pidfile, "services.derived.memory_search.daemon"
    )


# meiva:note
# Load the store and return the server that will serve it.
#
# The provider name (`MEIVA_EMBEDDING_BACKEND`) is a field of the config
# value, read once at the root: the store's matrix width and wire bound
# must match the provider that produced the vectors, and an unknown
# provider value fails fast instead of serving a half-mismatched search
# surface. A changed value takes effect on restart.
async def build_server(config: MemorySearchConfig) -> uvicorn.Server:
    descriptor = get_descriptor(config.embedding_name, revision=config.embedding_revision)
    store = MemoryStore(
        config.memory_search_data_dir / "vectors.npz",
        dim=descriptor.dim,
        fingerprint=descriptor.fingerprint,
    )
    await asyncio.to_thread(store.load)
    return uvicorn.Server(
        uvicorn.Config(
            build_app(store, config.memory_search_max_batch_rows, embedding_dim=descriptor.dim),
            host="127.0.0.1",
            port=config.memory_search_port,
            log_level="warning",
            access_log=False,
            log_config=None,
        )
    )


# meiva:note
# Serve until the graceful-shutdown signal fires.
async def run(config: MemorySearchConfig) -> None:
    server = await build_server(config)
    await server.serve()


def _serve(config: MemorySearchConfig) -> int:
    """Serve until a stop signal, own the pidfile, return the exit code."""
    # `asyncio.Runner`, not `asyncio.run`: `run` closes in a `finally` that
    # awaits `shutdown_default_executor`, joining the default executor's
    # workers — the store load among them — and a stop signal must never wait
    # on those (see `_hard_exit`). The runner is therefore never closed: after
    # the explicit drain below, teardown is skipped by the hard exit. During
    # serving, SIGTERM first drives uvicorn's own graceful stop; on the way
    # out `capture_signals` restores this daemon's handler and re-raises the
    # signal (uvicorn/server.py, 0.52.4), so it still lands in this
    # KeyboardInterrupt branch — not a normal return from `run()`.
    code = 0
    install_graceful_shutdown("memory_search")
    runner = asyncio.Runner()
    try:
        runner.run(run(config))
    except KeyboardInterrupt:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a retry must not abort the bounded exit
        _log.info("[memory-search] interrupted, shutting down")
        # The signal path skips Runner's own cancellation, so drain the loop's
        # tasks explicitly: uvicorn's serve coroutine unwinds through the
        # re-raised signal; the pidfile is removed by the finally below either
        # way. The executor is deliberately NOT drained.
        failures = cancel_and_drain(runner)
        if failures:
            _log.error("[memory-search] async shutdown failed: %r", failures)
            code = 1
    except Exception:
        _log.exception("[memory-search] daemon crashed — uncaught exception escaped run()")
        code = 1
    finally:
        remove_pidfile(config.memory_search_pidfile)
    return code


def _claim_pidfile(config: MemorySearchConfig) -> None:
    if _is_running(config):
        sys.exit(1)
    config.memory_search_pidfile.parent.mkdir(parents=True, exist_ok=True)
    if not acquire_pidfile(
        config.memory_search_pidfile, "services.derived.memory_search.daemon", pid=os.getpid()
    ):
        sys.exit(1)


def _main_explicit(config: MemorySearchConfig) -> None:
    """Explicit CLI launch: no `ConfigBoot`, no remote configuration, no event pipeline."""
    _claim_pidfile(config)
    _hard_exit(_serve(config))


def _main_configured(new_boot: Callable[[], ConfigBoot]) -> None:
    boot = new_boot()
    boot.boot()
    machine = ConfiguredMachineIdentity(boot)
    process_home = meiva_home().resolve()
    config = memory_search_config(config=boot)
    _claim_pidfile(config)
    image = LoadedCommit.capture()

    pipeline = build_pipeline(
        machine=machine,
        home=process_home,
        now=Clock(clock_config_from_boot(boot), timers=SYSTEM_TIMERS).now,
        otlp_enabled=lambda: boot.view.observability.telemetry_otlp_enabled,
        otlp_endpoint=lambda: boot.view.observability.telemetry_otlp_endpoint,
        rng=_new_rng(),
    )
    code = 0
    try:
        init_gateway_process(
            name="memory_search",
            producer=lambda: pipeline,
            machine_reader=machine.name,
            image=image,
            home=process_home,
        )
        code = _serve(config)
    finally:
        try:
            drain = pipeline.stop(timeout=2)
            if drain.status is DrainStatus.UNFINISHED:
                _log.warning("event pipeline stop unfinished: %s", drain)
        except Exception:
            _log.exception("event pipeline stop failed")
            code = 1
    _hard_exit(code)


def main(
    argv: Sequence[str] | None = None, *, new_boot: Callable[[], ConfigBoot] = ConfigBoot
) -> None:
    """Entry point. Any CLI flag selects the explicit launch (no `ConfigBoot`); no flags boots
    the configuration owner: pidfile -> log init -> serve -> cleanup."""
    args = sys.argv[1:] if argv is None else list(argv)
    if args:
        _main_explicit(parse_explicit_config(args, default_home=meiva_home()))
    else:
        _main_configured(new_boot)


if __name__ == "__main__":
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()
