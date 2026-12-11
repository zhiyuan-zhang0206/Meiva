# meiva:link docs/history/2026-12-11/pgbouncer-configuration-activation.md

import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from time import monotonic
from types import TracebackType
from typing import Self, override

from psycopg import (
    AsyncConnection,
    AsyncCursor,
    AsyncPipeline,
    Connection,
    Cursor,
    InternalError,
    OperationalError,
    Pipeline,
    errors,
    generators,
    pq,
    waiting,
)
from psycopg.abc import Params, PQGen, Query, QueryNoTemplate
from psycopg.pq.abc import PGconn, PGresult

from base.db.pooled_session import (
    PG_WORK_CLIENT_WAIT_S,
    PG_WORK_PIPELINE_OPTIONS,
    PG_WORK_TRANSACTION_SQL,
    shutdown_socket,
)

_WORK_OPTIONS = tuple(option.encode() for option in PG_WORK_TRANSACTION_SQL.split("; "))
_PIPELINE_WORK_OPTIONS = tuple(option.encode() for option in PG_WORK_PIPELINE_OPTIONS)
_IDLE = pq.TransactionStatus.IDLE
_WIRE_POLL_INTERVAL_S = 0.1


def _discard(pgconn: PGconn) -> None:
    if pgconn.status == pq.ConnStatus.OK:
        shutdown_socket(pgconn.socket)
    pgconn.finish()


class _WireDeadlineError(Exception):
    pass


def _with_wire_deadline[Result](gen: PQGen[Result]) -> PQGen[Result]:
    deadline = monotonic() + PG_WORK_CLIENT_WAIT_S
    try:
        direction = next(gen)
        while True:
            ready = yield direction
            if monotonic() >= deadline:
                raise _WireDeadlineError
            direction = gen.send(ready)
    except StopIteration as done:
        return done.value  # pyright: ignore[reportAny] - return of the typed generator


@contextmanager
def _wire_operation[Result](pgconn: PGconn, gen: PQGen[Result]) -> Generator[PQGen[Result]]:
    try:
        yield _with_wire_deadline(gen)
    except (_WireDeadlineError, asyncio.CancelledError, KeyboardInterrupt) as exc:
        _discard(pgconn)
        gen.close()
        if isinstance(exc, _WireDeadlineError):
            raise OperationalError(
                "pooled PostgreSQL operation exceeded its client deadline"
            ) from exc
        raise


class _WorkPipeline(Pipeline):
    @override
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if isinstance(exc_val, (KeyboardInterrupt, TimeoutError)):
            with self._lock:
                if self.command_queue or self.result_queue:
                    _discard(self.pgconn)
        if self.pgconn.status == pq.ConnStatus.BAD:
            self._exit(exc_val)
            return
        super().__exit__(exc_type, exc_val, exc_tb)

    @override
    def _exit_gen(self) -> PQGen[None]:
        try:
            self._enqueue_sync()
            yield from self._communicate_gen()
        finally:
            if self.pgconn.status == pq.ConnStatus.OK:
                yield from self._fetch_gen(flush=False)

    @override
    def _fetch_gen(self, *, flush: bool) -> PQGen[None]:
        if not flush and self.result_queue:
            yield from generators.send(self.pgconn)
        yield from super()._fetch_gen(flush=flush)


class _AsyncWorkPipeline(AsyncPipeline):
    @override
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if isinstance(exc_val, (asyncio.CancelledError, KeyboardInterrupt, TimeoutError)):
            async with self._lock:
                if self.command_queue or self.result_queue:
                    _discard(self.pgconn)
        if self.pgconn.status == pq.ConnStatus.BAD:
            self._exit(exc_val)
            return
        await super().__aexit__(exc_type, exc_val, exc_tb)

    @override
    def _exit_gen(self) -> PQGen[None]:
        try:
            self._enqueue_sync()
            yield from self._communicate_gen()
        finally:
            if self.pgconn.status == pq.ConnStatus.OK:
                yield from self._fetch_gen(flush=False)

    @override
    def _fetch_gen(self, *, flush: bool) -> PQGen[None]:
        if not flush and self.result_queue:
            yield from generators.send(self.pgconn)
        yield from super()._fetch_gen(flush=flush)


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

    @override
    def wait[Result](self, gen: PQGen[Result], interval: float = _WIRE_POLL_INTERVAL_S) -> Result:
        with _wire_operation(self.pgconn, gen) as operation:
            return waiting.wait(
                operation, self.pgconn.socket, interval=min(interval, _WIRE_POLL_INTERVAL_S)
            )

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

    @override
    @contextmanager
    def pipeline(self) -> Generator[Pipeline]:
        with self.lock:
            self._check_connection_ok()
            if (pipeline := self._pipeline) is None:
                pipeline = self._pipeline = _WorkPipeline(self)
        try:
            with pipeline:
                yield pipeline
        finally:
            if pipeline.level == 0:
                with self.lock:
                    if pipeline is self._pipeline:
                        self._pipeline = None

    @override
    @contextmanager
    def _pipeline_nolock(self) -> Generator[Pipeline]:
        if self._pipeline is not None:
            raise InternalError("cannot open an unguarded pipeline while another is active")
        pipeline = self._pipeline = _WorkPipeline(self, _no_lock=True)
        try:
            with pipeline:
                yield pipeline
        finally:
            if pipeline.level == 0 and pipeline is self._pipeline:
                self._pipeline = None


class AsyncWorkConnection[Row](AsyncConnection[Row]):
    work_policy = False

    @override
    async def wait[Result](
        self, gen: PQGen[Result], interval: float = _WIRE_POLL_INTERVAL_S
    ) -> Result:
        with _wire_operation(self.pgconn, gen) as operation:
            return await waiting.wait_async(
                operation, self.pgconn.socket, interval=min(interval, _WIRE_POLL_INTERVAL_S)
            )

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

    @override
    @asynccontextmanager
    async def pipeline(self) -> AsyncGenerator[AsyncPipeline]:
        async with self.lock:
            self._check_connection_ok()
            if (pipeline := self._pipeline) is None:
                pipeline = self._pipeline = _AsyncWorkPipeline(self)
        try:
            async with pipeline:
                yield pipeline
        finally:
            if pipeline.level == 0:
                async with self.lock:
                    if pipeline is self._pipeline:
                        self._pipeline = None

    @override
    @asynccontextmanager
    async def _pipeline_nolock(self) -> AsyncGenerator[AsyncPipeline]:
        if self._pipeline is not None:
            raise InternalError("cannot open an unguarded pipeline while another is active")
        pipeline = self._pipeline = _AsyncWorkPipeline(self, _no_lock=True)
        try:
            async with pipeline:
                yield pipeline
        finally:
            if pipeline.level == 0 and pipeline is self._pipeline:
                self._pipeline = None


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
        for option in _PIPELINE_WORK_OPTIONS:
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
