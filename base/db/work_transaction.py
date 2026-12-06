from collections.abc import Callable
from typing import Self, override

from psycopg import (
    AsyncConnection,
    AsyncCursor,
    Connection,
    Cursor,
    InternalError,
    errors,
    generators,
    pq,
)
from psycopg.abc import Params, PQGen, Query, QueryNoTemplate
from psycopg.pq.abc import PGconn, PGresult

from base.db.pooled_session import PG_WORK_TRANSACTION_SQL

_WORK_OPTIONS = tuple(option.encode() for option in PG_WORK_TRANSACTION_SQL.split("; "))
_IDLE = pq.TransactionStatus.IDLE


def _begin_work(pgconn: PGconn, begin: bytes) -> PQGen[PGresult]:
    pgconn.send_query(begin + b"; " + PG_WORK_TRANSACTION_SQL.encode())
    results = yield from generators.execute(pgconn)
    for result in results:
        if result.status == pq.ExecStatus.FATAL_ERROR:
            raise errors.error_from_result(result, encoding=pgconn._encoding)
    if len(results) != 3 or any(result.status != pq.ExecStatus.COMMAND_OK for result in results):
        raise InternalError("work transaction returned unexpected setup results")
    return results[-1]


class WorkConnection[Row](Connection[Row]):
    work_policy = False

    def enable_work_policy(self) -> None:
        self.cursor_factory = WorkCursor
        self.work_policy = True

    @override
    def _exec_command(
        self, command: QueryNoTemplate, result_format: pq.Format = pq.Format.TEXT
    ) -> PQGen[PGresult | None]:
        if (
            self.work_policy
            and isinstance(command, bytes)
            and command == self._get_tx_start_command()
        ):
            return (yield from _guarded_begin(self, super()._exec_command, command))
        return (yield from super()._exec_command(command, result_format))

    @override
    def _start_query(self) -> PQGen[None]:
        yield from _initialize_pipeline(self)
        yield from super()._start_query()


class AsyncWorkConnection[Row](AsyncConnection[Row]):
    work_policy = False

    def enable_work_policy(self) -> None:
        self.cursor_factory = AsyncWorkCursor
        self.work_policy = True

    @override
    def _exec_command(
        self, command: QueryNoTemplate, result_format: pq.Format = pq.Format.TEXT
    ) -> PQGen[PGresult | None]:
        if (
            self.work_policy
            and isinstance(command, bytes)
            and command == self._get_tx_start_command()
        ):
            return (yield from _guarded_begin(self, super()._exec_command, command))
        return (yield from super()._exec_command(command, result_format))

    @override
    def _start_query(self) -> PQGen[None]:
        yield from _initialize_pipeline(self)
        yield from super()._start_query()


type WorkLink[Row] = WorkConnection[Row] | AsyncWorkConnection[Row]


def _guarded_begin[Row](
    conn: WorkLink[Row], execute: Callable[[bytes], PQGen[PGresult | None]], command: bytes
) -> PQGen[PGresult | None]:
    if conn._pipeline is None:
        return (yield from _begin_work(conn.pgconn, command))
    yield from execute(command)
    for option in _WORK_OPTIONS:
        yield from execute(option)
    return None


def _initialize_pipeline[Row](conn: WorkLink[Row]) -> PQGen[None]:
    pipeline = conn._pipeline
    if (
        conn.work_policy
        and conn.autocommit
        and pipeline is not None
        and conn.pgconn.transaction_status == _IDLE
        and not pipeline.result_queue
    ):
        for option in _WORK_OPTIONS:
            yield from conn._exec_command(option)


def _standalone[Row](conn: WorkLink[Row]) -> bool:
    return (
        conn.work_policy
        and conn.autocommit
        and conn._pipeline is None
        and conn.pgconn.transaction_status == _IDLE
    )


class WorkCursor[Row](Cursor[Row]):
    @override
    def execute(
        self,
        query: Query,
        params: Params | None = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Self:
        conn = self.connection
        operation = self._execute_gen(query, params, prepare=prepare, binary=binary)
        with conn.lock:
            if isinstance(conn, WorkConnection) and _standalone(conn):
                try:
                    with conn._pipeline_nolock():
                        conn.wait(operation)
                except BaseException:
                    if conn.pgconn.transaction_status != _IDLE:
                        conn.close()
                    raise
            else:
                conn.wait(operation)
        return self


class AsyncWorkCursor[Row](AsyncCursor[Row]):
    @override
    async def execute(
        self,
        query: Query,
        params: Params | None = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Self:
        conn = self.connection
        operation = self._execute_gen(query, params, prepare=prepare, binary=binary)
        async with conn.lock:
            if isinstance(conn, AsyncWorkConnection) and _standalone(conn):
                try:
                    async with conn._pipeline_nolock():
                        await conn.wait(operation)
                except BaseException:
                    if conn.pgconn.transaction_status != _IDLE:
                        await conn.close()
                    raise
            else:
                await conn.wait(operation)
        return self
