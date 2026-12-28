# meiva:note
# What a script run leaves in its schedule's work directory besides the script and its log.
# `run-claim.json` proves which process a running run is, so a restarted host ends only that
# process and never one that got its pid later. `runs.json` is an Agent schedule's run history.
# `owner-told.json` names the last outage of any schedule that its owner was told of. Only a file that
# is not there says that there was no run. One that cannot be read, and a claim that cannot be
# checked, hold the schedule until they can. An Agent can write its own directory, so the content is
# not trusted: a damaged history reads as none, and the schedule goes on.
# meiva:link docs/decisions/agents/scheduling/2026-12-24-agent-script-schedules.md

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Final

import psutil
from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from base.host.atomic_io import write_text_atomic
from base.native_process.ownership import OwnedProcess

from .store import RunRow

CLAIM_FILE: Final[str] = "run-claim.json"
RUNS_FILE: Final[str] = "runs.json"
TOLD_FILE: Final[str] = "owner-told.json"
RESULTS_DIR: Final[str] = ".results"

_log = logging.getLogger(__name__)


class _Claim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    machine: str
    process: OwnedProcess


class _Told(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    outage: AwareDatetime


class RunHistory(BaseModel):
    """An Agent schedule's kept runs, the latest first."""

    # An unknown key costs nothing; refusing it would drop the whole history.
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    runs: tuple[RunRow, ...] = ()
    # Nominal fire instant of the latest non-running run before the last manual re-enable.
    breaker_reset_after: AwareDatetime | None = None


# None when there is no such file. One that cannot be read now raises, since that is no answer.
def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _read[T: BaseModel](path: Path, model: type[T]) -> T | None:
    raw = _read_bytes(path)
    if raw is None:
        return None
    try:
        return model.model_validate_json(raw)
    except ValidationError as exc:
        _log.warning("Schedule run record %s is ignored: %s", path, exc)
        return None


def schedule_directories(root: Path) -> dict[int, Path]:
    """The work directory of each schedule under `root`, by its id."""
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return {}
    return {int(entry.name): entry for entry in entries if entry.name.isdecimal()}


def read_history(directory: Path) -> RunHistory:
    return _read(directory / RUNS_FILE, RunHistory) or RunHistory()


# A script may have removed its own directory.
def write_history(directory: Path, history: RunHistory) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_text_atomic(directory / RUNS_FILE, history.model_dump_json(indent=1), sync_file=False)


def read_told(directory: Path) -> datetime | None:
    try:
        told = _read(directory / TOLD_FILE, _Told)
    except OSError:
        # A notice sent twice has the same key and arrives once.
        return None
    return None if told is None else told.outage


def write_told(directory: Path, outage: datetime) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = _Told(outage=outage).model_dump_json()
    write_text_atomic(directory / TOLD_FILE, text, sync_file=False)


def write_claim(directory: Path, machine: str, process: OwnedProcess) -> None:
    claim = _Claim(machine=machine, process=process)
    # On the disk at once: a claim that a power loss damaged would hold its schedule.
    write_text_atomic(directory / CLAIM_FILE, claim.model_dump_json())


def clear_claim(directory: Path) -> None:
    try:
        (directory / CLAIM_FILE).unlink(missing_ok=True)
    except OSError as exc:
        _log.warning("Schedule run claim in %s stays: %s", directory, exc)


def allocate_result_path(work_root: Path, slot_key: str) -> Path:
    """Create a private per-run result file path under `<work_root>/.results`."""
    results_dir = work_root / RESULTS_DIR
    results_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = sha256(slot_key.encode("utf-8")).hexdigest()
    path = results_dir / f"{digest}.json"
    remove_result_file(path)
    return path


def remove_result_file(path: Path | None) -> None:
    """Remove a per-run result file if present, logging instead of crashing settlement."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _log.warning("Schedule result file %s stays: %s", path, exc)


def consume_result_file(path: Path | None) -> tuple[bytes | None, str | None]:
    """Read and always remove a per-run result file; missing returns `(None, None)`."""
    if path is None:
        return None, None
    try:
        return path.read_bytes(), None
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        remove_result_file(path)


def clear_stale_results(work_root: Path, active: Collection[Path]) -> None:
    """Remove orphaned result files left behind by a killed host."""
    results_dir = work_root / RESULTS_DIR
    try:
        entries = list(results_dir.iterdir())
    except FileNotFoundError:
        return
    except OSError as exc:
        _log.warning("Schedule result directory %s cannot be cleaned: %s", results_dir, exc)
        return
    for entry in entries:
        if entry not in active and entry.is_file():
            remove_result_file(entry)


class ClaimUnverifiableError(RuntimeError):
    """Whether the process claimed in a directory is still there cannot be told now."""


def claimed_process(directory: Path, machine: str) -> OwnedProcess | None:
    """The process of the run claimed here while it is still that very process on this machine.

    None only when that is certain: there is no claim, it is another machine's, or its process is
    gone. Whatever keeps the claim from being checked raises `ClaimUnverifiableError`."""
    path = directory / CLAIM_FILE
    try:
        raw = _read_bytes(path)
        if raw is None:
            return None
        claim = _Claim.model_validate_json(raw)
        if claim.machine != machine:
            return None
        return claim.process if claim.process.live() else None
    # A `ValidationError` is a `ValueError`.
    except (psutil.Error, OSError, RuntimeError, ValueError) as exc:
        raise ClaimUnverifiableError(
            f"the run claimed in {path} cannot be checked, so it may go on "
            f"({type(exc).__name__}); remove the file if that process is gone"
        ) from exc
