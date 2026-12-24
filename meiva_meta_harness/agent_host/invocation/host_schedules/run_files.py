# meiva:note
# What a script run leaves in its schedule's work directory besides the script and its log.
# `run-claim.json` proves which process a running run is, so a restarted host ends only that
# process and never one that got its pid later. `runs.json` is an Agent schedule's run history and,
# for any schedule, whether its owner was already told that it fails. An Agent can write its own directory, so
# nothing here is trusted: a file that is missing or damaged reads as no claim or no history, and
# the schedule goes on.
# meiva:link docs/decisions/agents/scheduling/2026-12-24-agent-script-schedules.md

from __future__ import annotations

import logging
from pathlib import Path
from typing import Final

import psutil
from pydantic import BaseModel, ConfigDict, ValidationError

from base.host.atomic_io import write_text_atomic
from base.native_process.ownership import OwnedProcess

from .store import RunRow

CLAIM_FILE: Final[str] = "run-claim.json"
RUNS_FILE: Final[str] = "runs.json"

_log = logging.getLogger(__name__)


class _Claim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    machine: str
    process: OwnedProcess


class RunHistory(BaseModel):
    """An Agent schedule's kept runs, the latest first."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    owner_told: bool = False
    runs: tuple[RunRow, ...] = ()


def _read[T: BaseModel](path: Path, model: type[T]) -> T | None:
    try:
        return model.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValidationError) as exc:
        _log.warning("Schedule run record %s is ignored: %s", path, exc)
        return None


def read_history(directory: Path) -> RunHistory:
    return _read(directory / RUNS_FILE, RunHistory) or RunHistory()


def write_history(directory: Path, history: RunHistory) -> None:
    write_text_atomic(directory / RUNS_FILE, history.model_dump_json(indent=1), sync_file=False)


# Record whether the owner knows that the schedule fails; writes only a change.
def mark_owner_told(directory: Path, *, told: bool) -> None:
    history = read_history(directory)
    if history.owner_told == told:
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_history(directory, history.model_copy(update={"owner_told": told}))


def write_claim(directory: Path, machine: str, process: OwnedProcess) -> None:
    claim = _Claim(machine=machine, process=process)
    write_text_atomic(directory / CLAIM_FILE, claim.model_dump_json(), sync_file=False)


def clear_claim(directory: Path) -> None:
    try:
        (directory / CLAIM_FILE).unlink(missing_ok=True)
    except OSError as exc:
        _log.warning("Schedule run claim in %s stays: %s", directory, exc)


def claimed_process(directory: Path, machine: str) -> int | None:
    """The pid of the run claimed here, if it is this machine's and still that very process."""
    claim = _read(directory / CLAIM_FILE, _Claim)
    if claim is None or claim.machine != machine:
        return None
    try:
        return claim.process.pid if claim.process.live() else None
    except (psutil.Error, OSError, RuntimeError, ValueError) as exc:
        _log.warning("The run claimed in %s cannot be identified: %s", directory, exc)
        return None
