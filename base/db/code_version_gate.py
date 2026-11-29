# meiva:note
# Process database gate on pooled Postgres sessions.
#
# Direct connections (administrator, migration applier, `pg_dump`) and explicit
# targets (`connect_url`) are not gated. The `meiva` CLI is exempt by declaration
# (its operator factory passes an exempt `ProcessDbGate`): `meiva stop` writes to
# drain agents, and a host left behind must still be able to run it.
#

from __future__ import annotations

import time
from collections.abc import Callable

import psycopg
from psycopg.rows import tuple_row

from base.host.exit_codes import CODE_BEHIND_MINIMUM_EXIT_CODE
from base.log import logger

# meiva:note
# How stale the process-local copy of the refresh interval may be.
MIN_REFRESH_INTERVAL_S = 30.0
MINIMUM_CODE_VERSION_SQL = (
    "COALESCE((SELECT min_code_version FROM public.deployment_state WHERE id = 1), 0)"
)


def read_minimum_code_version(conn: psycopg.Connection) -> int:
    """Read the same cluster minimum used in the pooled session restore."""
    with conn.cursor(row_factory=tuple_row) as cur:
        _ = cur.execute(f"SELECT {MINIMUM_CODE_VERSION_SQL}")
        row = cur.fetchone()
    if row is None or not isinstance(row[0], int):
        raise TypeError("the deployment state query did not return an integer minimum")
    return row[0]


# meiva:note
# One process's database identity, shared by every database handle.
#
# The entry point supplies its captured-code reader and gate posture. Config
# refreshes, connection rebuilds and independent pools retain this same owner.
# Due/read observation intentionally remains two-phase: concurrent first
# restores may both read the minimum, as they did with the process timestamp.
class ProcessDbGate:
    def __init__(
        self,
        *,
        version: Callable[[], int],
        process: str,
        end_process: Callable[[int], None],
        exempt: bool = False,
    ) -> None:
        self._version = version
        self._process = process
        self._end_process = end_process
        self._exempt = exempt
        self._last_read_at: float | None = None

    # meiva:note
    # Whether this process should read the minimum in its restore SQL.
    def min_read_due(self) -> bool:
        if self._exempt:
            return False
        seen = self._last_read_at
        return seen is None or time.monotonic() - seen >= MIN_REFRESH_INTERVAL_S

    def observe_minimum(self, minimum: int) -> None:
        if self._exempt:
            return
        version = self._version()
        if version < minimum:
            logger.critical(
                "[db gate] {process} code version {version} is below cluster minimum {minimum}; "
                "upgrade this unit before it writes",
                process=self._process,
                version=version,
                minimum=minimum,
            )
            self._end_process(CODE_BEHIND_MINIMUM_EXIT_CODE)
            raise RuntimeError("Incompatible process could not be stopped")
        self._last_read_at = time.monotonic()

    # meiva:note
    # Shift the recorded read timestamp backward so tests can advance the refresh window without patching `time`.
    def age_last_read(self, seconds: float) -> None:
        if self._last_read_at is not None:
            self._last_read_at -= seconds

    def application_name(self) -> str:
        """Name the process image; an exempt CLI never resolves a Git version."""
        if self._exempt:
            return "meiva:cli"
        return f"meiva:{self._process}:v{self._version()}"
