# meiva:note
# Process database gate on pooled Postgres sessions.
#
# Direct connections (administrator, migration applier, `pg_dump`) and explicit
# targets (`connect_url`) are not gated. The `meiva` CLI is exempt by declaration
# (its operator factory passes an exempt `ProcessDbGate`): `meiva stop` writes to
# drain agents, and a host left behind must still be able to run it.
#

from __future__ import annotations

import re
from collections.abc import Callable
from typing import LiteralString

import psycopg
from psycopg.rows import tuple_row

from base.host.exit_codes import CODE_BEHIND_MINIMUM_EXIT_CODE
from base.log import logger

_APPLICATION_NAME_MAX_BYTES: LiteralString = "63"
_APPLICATION_LOCK_MARKER: LiteralString = " lock="

APPLICATION_LOCK_LABEL_SQL: LiteralString = (
    "(SELECT set_config('application_name', prefix || CASE "  # noqa: S608
    f"WHEN {_APPLICATION_NAME_MAX_BYTES} - octet_length(prefix) >= length('{_APPLICATION_LOCK_MARKER}') "
    f"THEN left('{_APPLICATION_LOCK_MARKER}' || %s, "
    f"{_APPLICATION_NAME_MAX_BYTES} - octet_length(prefix)) ELSE '' END, true) "
    f"FROM (SELECT split_part(current_setting('application_name'), '{_APPLICATION_LOCK_MARKER}', 1) "
    "AS prefix) AS app)"
)

MINIMUM_CODE_VERSION_SQL = (
    "COALESCE((SELECT min_code_version FROM public.deployment_state WHERE id = 1), 0)"
)


def application_code_version(application: object) -> int | None:
    if not isinstance(application, str):
        return None
    prefix = application.partition(_APPLICATION_LOCK_MARKER)[0]
    match = re.fullmatch(r"meiva:[a-zA-Z0-9_.-]+:v([1-9][0-9]{0,18})", prefix)
    return None if match is None else int(match[1])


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

    def checks_minimum(self) -> bool:
        return not self._exempt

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

    def application_name(self) -> str:
        """Name the process image; an exempt CLI never resolves a Git version."""
        if self._exempt:
            return "meiva:cli"
        return f"meiva:{self._process}:v{self._version()}"
