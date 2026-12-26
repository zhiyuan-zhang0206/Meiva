# meiva:note
# Built-in volume-triggered self-evolution schedule, checked every six hours.
# meiva:link schedules/README.md

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from base.paths.home import resolve_meiva_home, user_home
from schedules.jobs.entry import open_schedule_entry
from schedules.jobs.self_evolution.self_evolution import (
    SelfEvolutionError,
    default_fetch_snapshot,
    default_wake_agent,
    run_round,
)

_USAGE = "usage: self-evolution-schedule.py [--dry-run] [--force] [--init-cursor]"


@dataclass(frozen=True, slots=True)
class _CliFlags:
    dry_run: bool = False
    force: bool = False
    init_cursor: bool = False


def _parse_flags(argv: Sequence[str]) -> _CliFlags | None:
    dry_run = False
    force = False
    init_cursor = False
    for arg in argv:
        match arg:
            case "--dry-run":
                dry_run = True
            case "--force":
                force = True
            case "--init-cursor":
                init_cursor = True
            case "-h" | "--help":
                print(_USAGE)
                return None
            case _:
                sys.exit(f"self-evolution: unknown argument {arg!r}\n{_USAGE}")
    return _CliFlags(dry_run=dry_run, force=force, init_cursor=init_cursor)


if __name__ == "__main__":
    flags = _parse_flags(sys.argv[1:])
    if flags is None:
        sys.exit(0)
    home = resolve_meiva_home()
    account_home = user_home()
    with open_schedule_entry(home=home):
        try:
            _ = run_round(
                home=home,
                fetch=lambda request: default_fetch_snapshot(
                    os.environ, account_home=account_home, request=request
                ),
                wake=lambda owner, prompt, key: default_wake_agent(
                    owner, prompt, key, env=os.environ
                ),
                dry_run=flags.dry_run,
                force=flags.force,
                init_cursor=flags.init_cursor,
            )
        except SelfEvolutionError as error:
            sys.exit(f"self-evolution: {error}")
