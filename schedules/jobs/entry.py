# meiva:note
# A fresh schedule entry retains the loaded image instead of relabeling code after checkout changes.
# meiva:link schedules/docs/entry-composition.md

import random
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from base.agents.context import MeivaContext, deferred_event_bus
from base.agents.context.identity import AgentIdentity
from base.clock import SYSTEM_TIMERS, Clock
from base.daemon.schedules.inputs import ScheduleInputs, schedule_entry
from base.log import prepare_process_logging
from base.native_process.loaded_commit import LoadedCommit
from base.telemetry import bind_identity_if_unbound
from meiva.boot import (
    ClientInputs,
    deferred_clock_now,
    environment_clock,
    environment_machine,
    process_clients,
)
from meiva.sdk_surface import process_context

__all__ = ["fresh_schedule_entry", "open_schedule_entry", "schedule_entry"]


# meiva:note
# The cluster wall clock (`MEIVA_TIMEZONE`, cluster-pinned), never the host's OS timezone: the fleet
# fires at one instant wherever each machine sits, and a weekly cron read host-locally lands the run
# on the wrong calendar day, not merely at the wrong hour. An entry reads it once and hands the value
# down, so a changed value waits for the schedule's next restart.
# meiva:link schedules/README.md
def cluster_timezone() -> str:
    return Clock.from_settings().timezone


# meiva:note
# `image` is the commit the process loaded and `home` is the home the script's entry resolved.
# Both are the caller's values: the entry reads neither from the checkout it happens to sit in.
# `environment` is the launch environment a caller hands in; without one the entry boots its own
# from `home` (`boot_process_environment`). Every value below reads that one mapping.
@contextmanager
def fresh_schedule_entry(
    *,
    image: LoadedCommit,
    home: Path,
    environment: dict[str, str] | None = None,
) -> Generator[ScheduleInputs]:
    import meiva

    from base.host.env.boot_actions import boot_process_environment

    process_env = dict(environment) if environment is not None else boot_process_environment(home)
    machine = environment_machine(process_env)
    prior = getattr(meiva, "context", None)
    rng = random.SystemRandom()
    clients = process_clients(
        inputs=ClientInputs.from_environment(process_env), machine=machine, home=home, rng=rng
    )
    schedule_raw = process_env.get("MEIVA_SCHEDULE_ID")
    owner_raw = process_env.get("MEIVA_AGENT_ID")
    identity = None
    if schedule_raw is not None:
        schedule_id = int(schedule_raw)
        owner_agent_id = int(owner_raw) if owner_raw is not None else None
        identity = AgentIdentity(
            agent_id=owner_agent_id,
            owns_loop=owner_agent_id is None,
            actor=f"schedule:{schedule_id}",
        )
    process_context.bind_context(
        MeivaContext(
            identity=identity,
            clients=clients,
            machine=machine,
            clock_factory=lambda: environment_clock(process_env),
            meiva_home=home,
            user_home=Path.home(),
            environ=process_env,
            rng=rng,
            bus_factory=deferred_event_bus(rng=rng, timers=SYSTEM_TIMERS),
        )
    )
    try:
        yield ScheduleInputs(clients.event_pipeline, image, machine=machine, home=home)
    except BaseException as primary:
        try:
            clients.close(pipeline_timeout=2)
        except BaseException as cleanup:
            primary.add_note(f"schedule entry cleanup failed: {cleanup!r}")
        raise
    else:
        clients.close(pipeline_timeout=2)
    finally:
        if prior is None:
            process_context.unbind_context()
        else:
            process_context.bind_context(prior)


# meiva:note
# A script's `__main__` hands over `MEIVA_SCHEDULE_INPUTS` (what the runner injected, or `None`
# when the script is run by hand). Inputs from a runner are borrowed as they are; a hand run
# opens process logging and owns a fresh entry for the image this process loaded.
#
# `process` is the schedule's telemetry process (`debt-sweep-daily`, `harness-cli-update`, ...), bound here
# ahead of the first event the process writes. Left to the SDK, the process is labelled `sdk`, and
# `sdk` is a loss-only process: the OTLP `MeterProvider` is then built once with a view that drops
# every metric, and the later `init_gateway_process(name)` renames the logs but cannot rebuild it.
# A launched schedule (`MEIVA_SCHEDULE_ID` in its environment, the production launch) is labelled
# `sdk` already at its script's top-level `import meiva`, so the binding replaces that SDK label
# as well as the unnamed state; it never renames any other name, so a runner-hosted entry keeps
# the runner's.
def open_schedule_entry(
    borrowed: ScheduleInputs | None, *, home: Path, process: str | None = None
) -> AbstractContextManager[ScheduleInputs]:
    if process is not None:
        image = process_context.loaded_code_image()
        bind_identity_if_unbound(
            process=process,
            home=home,
            now=deferred_clock_now,
            deployed_sha=image.sha,
        )
    if borrowed is not None:
        return schedule_entry(borrowed)
    prepare_process_logging()
    return fresh_schedule_entry(image=process_context.loaded_code_image(), home=home)
