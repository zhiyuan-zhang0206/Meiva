# meiva:link cli/commands/data_plane/docs/data-plane-pooler-and-stop.md

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Literal

import psycopg
from psycopg.rows import TupleRow, dict_row

from base.db.connections import connect_url_async
from base.host.db_authority.delivery import POOLER_ADMIN
from base.host.net.url_secret import url_with_userinfo

__all__ = ["PoolerBusyError", "PoolerConsole"]


class PoolerBusyError(RuntimeError):
    pass


@dataclass(frozen=True)
class PoolerConsole:
    port: int
    password: str = field(repr=False)

    async def _connect(self) -> psycopg.AsyncConnection[TupleRow]:
        url = url_with_userinfo(
            f"postgresql://@127.0.0.1:{self.port}/pgbouncer", POOLER_ADMIN, self.password
        )
        return await connect_url_async(url, autocommit=True, unbounded=True)

    def execute(self, command: Literal["RELOAD", "RESUME"], *, timeout_s: float) -> None:
        async def send() -> None:
            async with asyncio.timeout(timeout_s), await self._connect() as conn:
                _ = await conn.execute(command, prepare=False)

        asyncio.run(send())

    def pause(self, *, timeout_s: float, resume_wait_s: float) -> None:
        async def pause_if_idle() -> None:
            pause_sent = False
            try:
                async with asyncio.timeout(timeout_s), await self._connect() as conn:
                    async with conn.cursor(row_factory=dict_row) as cursor:
                        _ = await cursor.execute("SHOW POOLS", prepare=False)
                        for row in await cursor.fetchall():
                            if row["database"] != "pgbouncer" and (
                                row["sv_active"] or row["cl_waiting"]
                            ):
                                raise PoolerBusyError(
                                    "the pooler has active or idle transactions or waiting clients"
                                )
                    pause_sent = True
                    _ = await conn.execute("PAUSE", prepare=False)
            except (TimeoutError, psycopg.OperationalError, asyncio.CancelledError):
                if pause_sent:
                    try:
                        async with asyncio.timeout(resume_wait_s), await self._connect() as conn:
                            _ = await conn.execute("RESUME", prepare=False)
                    except psycopg.Error as error:
                        if error.diag.message_primary != "pooler is not paused/suspended":
                            raise RuntimeError(
                                "could not confirm PgBouncer resumed. Check SHOW STATE and run "
                                "RESUME on the PgBouncer admin console if paused"
                            ) from error
                    except TimeoutError as error:
                        raise RuntimeError(
                            "PgBouncer RESUME timed out. Check SHOW STATE and run RESUME "
                            "on the PgBouncer admin console if paused"
                        ) from error
                raise

        asyncio.run(pause_if_idle())
