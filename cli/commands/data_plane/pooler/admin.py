# meiva:link cli/commands/data_plane/docs/data-plane-pooler-and-stop.md

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Literal

import psycopg
from psycopg.rows import TupleRow, dict_row

from base.clock import Deadline
from base.db.connections import connect_url_async
from base.host.db_authority.delivery import POOLER_ADMIN
from base.host.net.url_secret import url_with_userinfo

__all__ = ["PoolerBusyError", "PoolerConsole"]


class PoolerBusyError(RuntimeError):
    pass


def _remaining(deadline: Deadline) -> float:
    remaining = deadline.left()
    if remaining is None:
        raise TimeoutError
    return remaining


async def _command[Result](
    conn: psycopg.AsyncConnection[TupleRow], query: Coroutine[object, object, Result]
) -> Result:
    async def outcome() -> Result | Exception:
        try:
            return await query
        except Exception as error:
            return error

    async with asyncio.TaskGroup() as group:
        task = group.create_task(outcome())
        try:
            _ = await asyncio.wait((task,))
        except asyncio.CancelledError:
            await conn.close()
            raise
    result = task.result()
    if isinstance(result, Exception):
        raise result
    return result


async def _require_idle_pool(conn: psycopg.AsyncConnection[TupleRow]) -> None:
    async with conn.cursor(row_factory=dict_row) as cursor:
        _ = await _command(conn, cursor.execute("SHOW POOLS", prepare=False))
        rows = await cursor.fetchall()
    if any(
        row["database"] != "pgbouncer" and (row["sv_active"] or row["cl_waiting"]) for row in rows
    ):
        raise PoolerBusyError("the pooler has active or idle transactions or waiting clients")


@dataclass(frozen=True)
class PoolerConsole:
    port: int
    password: str = field(repr=False)

    async def _connect(self) -> psycopg.AsyncConnection[TupleRow]:
        url = url_with_userinfo(
            f"postgresql://@127.0.0.1:{self.port}/pgbouncer", POOLER_ADMIN, self.password
        )
        return await connect_url_async(url, autocommit=True, unbounded=True)

    async def _send(self, command: Literal["RELOAD", "RESUME"], timeout_s: float) -> None:
        async with asyncio.timeout(timeout_s), await self._connect() as conn:
            _ = await _command(conn, conn.execute(command, prepare=False))

    def execute(self, command: Literal["RELOAD", "RESUME"], *, timeout_s: float) -> None:
        asyncio.run(self._send(command, timeout_s))

    async def _resume_interrupted_pause(self, timeout_s: float) -> None:
        try:
            await self._send("RESUME", timeout_s)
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

    def pause(self, *, deadline: Deadline, resume_wait_s: float) -> None:
        async def pause_if_idle() -> None:
            pause_sent = False
            try:
                async with asyncio.timeout(_remaining(deadline)):
                    conn = await self._connect()
                async with conn:
                    async with asyncio.timeout(_remaining(deadline)):
                        await _require_idle_pool(conn)
                    async with asyncio.timeout(_remaining(deadline)):
                        pause_sent = True
                        _ = await _command(conn, conn.execute("PAUSE", prepare=False))
            except (TimeoutError, psycopg.OperationalError, asyncio.CancelledError) as error:
                server_rejected = (
                    isinstance(error, psycopg.Error) and error.diag.sqlstate is not None
                )
                if pause_sent and not server_rejected:
                    await self._resume_interrupted_pause(resume_wait_s)
                raise

        asyncio.run(pause_if_idle())
