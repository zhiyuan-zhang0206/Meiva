# meiva:note
# A fresh schedule entry retains the loaded image instead of relabeling code after checkout changes.
# meiva:link schedules/docs/entry-composition.md

import random
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from meiva.support.context import MeivaContext
from meiva.support.context.identity import launched_identity
from mmhr.agent_host.daemon.schedules.inputs import ScheduleInputs
from base.host.boundary.untyped import object_of
from base.log import prepare_process_logging
from base.native_process.loaded_commit import LoadedCommit
from base.paths.home import user_home
from base.paths.host_home import host_home
from meiva.boot import (
    ClientInputs,
    launched_clock,
    launched_host_identity,
    process_clients,
)
from meiva.sdk_surface.context.process import process_context

__all__ = ["fresh_schedule_entry", "open_schedule_entry"]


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
    host_identity = launched_host_identity(process_env)
    clock = launched_clock(process_env)
    prior = object_of(getattr, meiva, "context", None)
    rng = random.SystemRandom()
    account_home = user_home()
    clients = process_clients(inputs=ClientInputs.launched(), home=home)
    process_context.bind_context(
        MeivaContext(
            identity=launched_identity(process_env),
            clients=clients,
            host_identity=host_identity,
            clock_factory=lambda: clock,
            meiva_home=home,
            user_home=account_home,
            host_home=host_home(process_env, user_home=account_home),
            environ=process_env,
            rng=rng,
        )
    )
    try:
        yield ScheduleInputs(image, host_identity=host_identity, home=home)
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
# A script's `__main__` opens process logging and owns a fresh entry for the image this process
# loaded and the home it resolved.
def open_schedule_entry(*, home: Path) -> AbstractContextManager[ScheduleInputs]:
    prepare_process_logging()
    return fresh_schedule_entry(image=process_context.loaded_code_image(), home=home)
