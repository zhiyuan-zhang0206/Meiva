"""The standalone CI samplers' finite event-writer lifetime."""

import random
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_general
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config.domains.general import GeneralSettings
from base.config.domains.observability.settings import ObservabilitySettings
from base.host.env.boot_actions import boot_process_environment
from base.log import logger
from base.telemetry import DrainStatus, EventPipeline, build_pipeline

__all__ = ["drain_event_pipeline", "owned_event_pipeline"]


# meiva:note
# The process's random generator, built once at its entry: the event pipeline mints its
# `service.instance.id` from it, and an identifier is not a secret, so it is a plain
# `random.Random`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


@contextmanager
def drain_event_pipeline(process: str, pipeline: EventPipeline) -> Generator[EventPipeline]:
    primary: BaseException | None = None
    try:
        yield pipeline
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            receipt = pipeline.stop(timeout=2)
            if receipt.status is DrainStatus.UNFINISHED:
                logger.error("{} event writer remains unfinished after its drain budget", process)
        except BaseException as cleanup:
            if primary is None:
                raise
            primary.add_note(f"exporter event writer cleanup failed: {cleanup!r}")


@contextmanager
def owned_event_pipeline(process: str, *, home: Path) -> Generator[EventPipeline]:
    """Own the sampler's actual writer; a scheduled caller supplies its existing producer.

    The standalone sampler owns its process, so the writer's values come from the environment it
    boots for `home`."""
    env = boot_process_environment(home)
    general = GeneralSettings.from_environment(env)
    observability = ObservabilitySettings.from_environment(env)
    pipeline = build_pipeline(
        machine=ConfiguredMachineIdentity(general),
        home=home,
        now=Clock(
            clock_config_from_general(general, timezone_set="MEIVA_TIMEZONE" in env),
            timers=SYSTEM_TIMERS,
        ).now,
        otlp_enabled=lambda: observability.telemetry_otlp_enabled,
        otlp_endpoint=lambda: observability.telemetry_otlp_endpoint,
        rng=_new_rng(),
    )
    with drain_event_pipeline(process, pipeline):
        yield pipeline
