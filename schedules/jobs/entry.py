# meiva:note
# A fresh schedule entry retains the loaded image instead of relabeling code after checkout changes.
# meiva:link schedules/docs/entry-composition.md

import random
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from base.agents.context import MeivaContext
from base.agents.context.identity import AgentIdentity
from base.daemon.schedules.inputs import ScheduleInputs, schedule_entry
from base.log import prepare_process_logging
from base.native_process.loaded_commit import LoadedCommit
from base.paths.home import user_home
from meiva.boot import (
    ClientInputs,
    launched_clock,
    launched_machine,
    process_clients,
)
from meiva.sdk_surface import process_context

__all__ = ["fresh_schedule_entry", "open_schedule_entry", "schedule_entry"]


# meiva:note
# `image` is the commit the process loaded and `home` is the home the script's entry resolved.
# Both are the caller's values: the entry reads neither from the checkout it happens to sit in.
# `environment` is the launch environment a caller hands in; without one the entry reads this
# process's own environment (what the host launched it with). Every value below reads that one
# mapping; no `.env` is read.
@contextmanager
def fresh_schedule_entry(
    *,
    image: LoadedCommit,
    home: Path,
    environment: dict[str, str] | None = None,
) -> Generator[ScheduleInputs]:
    import os

    import meiva

    process_env = dict(environment) if environment is not None else dict(os.environ)
    machine = launched_machine(process_env)
    clock = launched_clock(process_env)
    prior = getattr(meiva, "context", None)
    rng = random.SystemRandom()
    clients = process_clients(inputs=ClientInputs.launched(), home=home)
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
            clock_factory=lambda: clock,
            meiva_home=home,
            user_home=user_home(),
            environ=process_env,
            rng=rng,
        )
    )
    try:
        yield ScheduleInputs(image, machine=machine, home=home)
    except BaseException as primary:
        try:
            clients.close()
        except BaseException as cleanup:
            primary.add_note(f"schedule entry cleanup failed: {cleanup!r}")
        raise
    else:
        clients.close()
    finally:
        if prior is None:
            process_context.unbind_context()
        else:
            process_context.bind_context(prior)


# meiva:note
# A script's `__main__` hands over `MEIVA_SCHEDULE_INPUTS` (what the runner injected, or `None`
# when the script is run by hand). Inputs from a runner are borrowed as they are; a hand run
# opens process logging and owns a fresh entry for the image this process loaded.
def open_schedule_entry(
    borrowed: ScheduleInputs | None, *, home: Path
) -> AbstractContextManager[ScheduleInputs]:
    if borrowed is not None:
        return schedule_entry(borrowed)
    prepare_process_logging()
    return fresh_schedule_entry(image=process_context.loaded_code_image(), home=home)
