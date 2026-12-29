from __future__ import annotations

import asyncio
import logging
import re
import secrets
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    AllocateShellSession,
    RenewShellSession,
    ShellNotifyPolicy,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.results import (
    ShellSessionAllocated,
    ShellSessionRenewed,
    ShellSessionRow,
    ShellSessionsListed,
)
from base.daemon.pty.backend import PtySessionBackend, get_shell_backend
from base.daemon.pty.paths import service_socket_path
from base.db.sqlite.schema import SchemaVersionError
from base.db.sqlite.write import WriteConnectionRejectedError
from base.host.boundary.untyped import object_of, object_sequence
from base.paths import agent_workspace_path, run_dir
from mmhr.agent_host.invocation.host_local import HostLocalWrites, VersionedValue
from mmhr.domain.inbox import sqlite_store
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    Insert,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
    decide_inbound,
)
from mmhr.host.env.names import session_name
from mmhr.storage.schemas.shells import SHELLS_DB

_log = logging.getLogger(__name__)
_EXIT_MARKER_RE = re.compile(r"\[exit (\d+)\]\s*$")
_STARTUP_WINDOW = timedelta(seconds=2)
_TAIL_READ_BYTES = 4096
_EXIT_TAIL_BYTES = 256
_TAIL_LINES = 3


class ShellNotFoundError(LookupError): ...


class ShellExpiredError(ValueError): ...


class ShellStoreUnavailableError(RuntimeError):
    """This Host cannot read or write its shells now, so nothing was started or changed."""

    def __init__(self, why: str) -> None:
        super().__init__(
            f"shell sessions are unavailable on this machine ({why}); "
            "the Host keeps trying to open their store, so try again later"
        )


@dataclass(frozen=True, slots=True)
class _StoredShell:
    agent: UUID
    session_id: int
    pty_name: str
    label: str | None
    cwd: str
    created_at: datetime
    expires_at: datetime
    is_background: bool
    notify_policy: ShellNotifyPolicy | None
    log_path: str | None
    completion_token: str | None
    completed_at: datetime | None
    exit_code: int | None
    completion_delivered_at: datetime | None
    reaped_at: datetime | None
    released_at: datetime | None

    def to_wire(self) -> ShellSessionRow:
        return ShellSessionRow(
            session_id=self.session_id,
            pty_name=self.pty_name,
            label=self.label,
            cwd=self.cwd,
            created_at=self.created_at,
            expires_at=self.expires_at,
            is_background=self.is_background,
            notify_policy=self.notify_policy,
            log_path=self.log_path,
        )


def _parse_dt(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _opt_dt(raw: object) -> datetime | None:
    return None if raw is None else _parse_dt(str(raw))


def _opt_policy(raw: object) -> ShellNotifyPolicy | None:
    if raw == "always":
        return "always"
    if raw == "on_failure":
        return "on_failure"
    if raw == "never":
        return "never"
    return None


_ROW_ADAPTER: TypeAdapter[tuple[object, ...]] = TypeAdapter(tuple[object, ...])


def _row_tuple(raw: object) -> tuple[object, ...]:
    return _ROW_ADAPTER.validate_python(raw)


def _decode_row(raw: object) -> _StoredShell:
    cols = _row_tuple(raw)
    return _StoredShell(
        agent=UUID(str(cols[0])),
        session_id=int(str(cols[1])),
        pty_name=str(cols[2]),
        label=None if cols[3] is None else str(cols[3]),
        cwd=str(cols[4]),
        created_at=_parse_dt(str(cols[5])),
        expires_at=_parse_dt(str(cols[6])),
        is_background=bool(int(str(cols[7]))),
        notify_policy=_opt_policy(cols[8]),
        log_path=None if cols[9] is None else str(cols[9]),
        completion_token=None if cols[10] is None else str(cols[10]),
        completed_at=_opt_dt(cols[11]),
        exit_code=None if cols[12] is None else int(str(cols[12])),
        completion_delivered_at=_opt_dt(cols[13]),
        reaped_at=_opt_dt(cols[14]),
        released_at=_opt_dt(cols[15]),
    )


def _pty_session_name(agent: UUID, alias: int | None, session_id: int, label: str | None) -> str:
    tag = str(alias) if alias is not None else agent.hex[:12]
    base = f"{session_name(f'agent-{tag}')}-shell-{session_id}"
    return f"{base}-{label}" if label else base


def _should_notify(policy: ShellNotifyPolicy | None, exit_code: int) -> bool:
    if policy == "never":
        return False
    if policy == "on_failure":
        return exit_code != 0
    return True


def _read_exit_marker(log_path: str | None) -> int | None:
    if not log_path:
        return None
    path = Path(log_path)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > _EXIT_TAIL_BYTES:
                _ = handle.seek(size - _EXIT_TAIL_BYTES)
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    match = _EXIT_MARKER_RE.search(tail)
    return None if match is None else min(255, max(0, int(match.group(1))))


def _read_log_tail(log_path: str | None) -> tuple[str, ...]:
    if not log_path:
        return ()
    path = Path(log_path)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > _TAIL_READ_BYTES:
                _ = handle.seek(size - _TAIL_READ_BYTES)
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ()
    lines = [line for line in raw.splitlines() if line.strip()]
    if lines and _EXIT_MARKER_RE.fullmatch(lines[-1].strip()):
        lines.pop()
    return tuple(lines[-_TAIL_LINES:])


def _format_completion_message(row: _StoredShell, exit_code: int, *, timed_out: bool) -> str:
    title = (
        f"Background command '{row.label}'" if row.label else f"Background shell {row.session_id}"
    )
    if timed_out:
        header = f"{title} timed out after its TTL and was killed (exit code {exit_code})."
    else:
        header = f"{title} finished with exit code {exit_code}."
    parts = [header]
    if row.log_path:
        parts.append(f"Full output at {row.log_path}.")
    tail = _read_log_tail(row.log_path)
    if tail:
        parts.append("Last output lines:\n" + "\n".join(tail))
    return "\n".join(parts)


_SELECT_ONE = """
SELECT agent_uuid, session_id, pty_name, label, cwd, created_at, expires_at,
       is_background, notify_policy, log_path, completion_token, completed_at,
       exit_code, completion_delivered_at, reaped_at, released_at
FROM agent_shells
WHERE agent_uuid = ? AND session_id = ?
"""

_SELECT_ACTIVE_AGENT = """
SELECT agent_uuid, session_id, pty_name, label, cwd, created_at, expires_at,
       is_background, notify_policy, log_path, completion_token, completed_at,
       exit_code, completion_delivered_at, reaped_at, released_at
FROM agent_shells
WHERE agent_uuid = ?
  AND released_at IS NULL
  AND reaped_at IS NULL
  AND completed_at IS NULL
ORDER BY session_id ASC
"""

_SELECT_BACKGROUND_ONE = """
SELECT agent_uuid, session_id, pty_name, label, cwd, created_at, expires_at,
       is_background, notify_policy, log_path, completion_token, completed_at,
       exit_code, completion_delivered_at, reaped_at, released_at
FROM agent_shells
WHERE agent_uuid = ? AND session_id = ? AND is_background = 1
"""

_SELECT_OPEN = """
SELECT agent_uuid, session_id, pty_name, label, cwd, created_at, expires_at,
       is_background, notify_policy, log_path, completion_token, completed_at,
       exit_code, completion_delivered_at, reaped_at, released_at
FROM agent_shells
WHERE released_at IS NULL
  AND reaped_at IS NULL
  AND (completed_at IS NULL OR (is_background = 1 AND completion_delivered_at IS NULL))
"""


# meiva:note
# The shells of this Host's Agents and the store that names them. The store is beside the core: the
# Host serves while it cannot be opened, and until `open` succeeds every call here raises
# `ShellStoreUnavailableError`. Nothing about a running command is lost meanwhile. It runs in the
# PTY service and writes its exit into its own log, where the first sweep after the store opens
# finds it and tells the Agent.
class HostShells:
    def __init__(
        self,
        writes: HostLocalWrites,
        home: Path,
        now: Callable[[], datetime],
        *,
        meiva_home: Path,
        backend: PtySessionBackend | None = None,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        self._writes = writes
        self._home = home
        self._meiva_home = meiva_home
        self._now = now
        self._db_path = home / "state" / "shells.sqlite3"
        self._closed_because: str | None = "their store is not open yet"
        self._backend = backend
        self._token_factory = token_factory
        self._open_shell_cache: VersionedValue[tuple[tuple[UUID, datetime], ...]] = VersionedValue()

    def open(self) -> None:
        """Create or upgrade the store; the calls here work once this returns."""
        node = self._writes.node
        try:
            self._db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with suppress(OSError):
                self._db_path.parent.chmod(0o700)
            SHELLS_DB.ensure(self._db_path, darwin=node.darwin, timeout_s=node.timeout_s)
        except (Exception, SchemaVersionError) as error:
            self._closed_because = f"{type(error).__name__}: {error}"
            raise
        self._closed_because = None

    def require_open(self) -> None:
        if self._closed_because is not None:
            raise ShellStoreUnavailableError(self._closed_because)

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def pty_socket(self) -> Path:
        return service_socket_path(run_dir(self._home))

    def _pty_backend(self) -> PtySessionBackend:
        if self._backend is not None:
            return self._backend
        backend = get_shell_backend(home=self._home)
        if not isinstance(backend, PtySessionBackend):
            raise TypeError(f"Expected PtySessionBackend, got {type(backend).__name__}")
        return backend

    def _write_tx(self) -> AbstractContextManager[Connection]:
        return self._transaction(
            SHELLS_DB.write(
                self._db_path,
                darwin=self._writes.node.darwin,
                timeout_s=self._writes.node.timeout_s,
            )
        )

    def _read_tx(self) -> AbstractContextManager[Connection]:
        return self._transaction(
            SHELLS_DB.read(self._db_path, timeout_s=self._writes.node.timeout_s)
        )

    @contextmanager
    def _transaction(self, store: AbstractContextManager[Connection]) -> Generator[Connection]:
        self.require_open()
        try:
            with store as conn:
                yield conn
        except (
            FileNotFoundError,
            SQLiteError,
            WriteConnectionRejectedError,
            SchemaVersionError,
        ) as error:
            raise ShellStoreUnavailableError(f"{type(error).__name__}: {error}") from error

    def allocate(
        self,
        agent: UUID,
        request: AllocateShellSession,
        *,
        alias: int | None = None,
    ) -> ShellSessionAllocated:
        self._writes.require_not_moving(agent)
        created = self._now().astimezone(UTC)
        expires = created + timedelta(seconds=request.ttl_seconds)
        token = (
            self._token_factory()
            if request.is_background and self._token_factory is not None
            else None
        )
        agent_str = str(agent)
        with self._write_tx() as conn:
            cursor = conn.execute(
                "SELECT next_session_index FROM agent_shell_counters WHERE agent_uuid = ?",
                (agent_str,),
            )
            cur = object_of(cursor.fetchone)
            session_id = 0 if cur is None else int(str(_row_tuple(cur)[0]))
            _ = conn.execute(
                "INSERT INTO agent_shell_counters (agent_uuid, next_session_index) "
                "VALUES (?, ?) ON CONFLICT(agent_uuid) DO UPDATE SET next_session_index = ?",
                (agent_str, session_id + 1, session_id + 1),
            )
            pty_name = _pty_session_name(agent, alias, session_id, request.label)
            log_path = request.log_path
            if log_path is None and request.is_background:
                workspace = agent_workspace_path(self._meiva_home, agent)
                slug = request.label or "background"
                log_path = str(workspace / ".shell_logs" / f"{session_id}_{slug}.log")
            _ = conn.execute(
                """
                INSERT INTO agent_shells (
                    agent_uuid, session_id, pty_name, label, cwd,
                    created_at, expires_at, is_background, notify_policy,
                    log_path, completion_token
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent_str,
                    session_id,
                    pty_name,
                    request.label,
                    request.cwd,
                    created.isoformat(),
                    expires.isoformat(),
                    1 if request.is_background else 0,
                    request.notify_policy,
                    log_path,
                    token,
                ),
            )
        return ShellSessionAllocated(
            session_id=session_id,
            pty_name=pty_name,
            pty_socket=self.pty_socket,
            expires_at=expires,
            completion_token=token,
            log_path=log_path,
        )

    def renew(
        self,
        agent: UUID,
        request: RenewShellSession,
    ) -> ShellSessionRenewed:
        current_time = self._now().astimezone(UTC)
        new_expiry = current_time + timedelta(seconds=request.ttl_seconds)
        with self._write_tx() as conn:
            cursor = conn.execute(_SELECT_ONE, (str(agent), request.session_id))
            raw = object_of(cursor.fetchone)
            if raw is None:
                raise ShellNotFoundError(f"shell session {request.session_id} not found")
            row = _decode_row(raw)
            if (
                row.released_at is not None
                or row.reaped_at is not None
                or row.completed_at is not None
            ):
                raise ShellNotFoundError(f"shell session {request.session_id} is no longer active")
            if row.expires_at <= current_time:
                raise ShellExpiredError(f"shell session {request.session_id} has expired")
            _ = conn.execute(
                "UPDATE agent_shells SET expires_at = ? WHERE agent_uuid = ? AND session_id = ?",
                (new_expiry.isoformat(), str(agent), request.session_id),
            )
        return ShellSessionRenewed(previous_expires_at=row.expires_at, expires_at=new_expiry)

    def release(
        self,
        agent: UUID,
        session_id: int,
    ) -> None:
        now_iso = self._now().astimezone(UTC).isoformat()
        with self._write_tx() as conn:
            _ = conn.execute(
                """
                UPDATE agent_shells
                SET released_at = COALESCE(released_at, ?)
                WHERE agent_uuid = ? AND session_id = ?
                """,
                (now_iso, str(agent), session_id),
            )

    def stop_all(self, agent: UUID) -> tuple[str, ...]:
        """End every shell of this Agent and say which were running. A finished background task
        whose result it has not received yet is delivered first."""
        running: list[str] = []
        names: set[str] = set()
        for row in (row for row in self._open_rows() if row.agent == agent):
            if row.completed_at is None:
                label = f" {row.label}" if row.label else ""
                running.append(f"#{row.session_id}{label} in {row.cwd}")
            else:
                code = 0 if row.exit_code is None else row.exit_code
                _ = self.complete_background(agent, row.session_id, code)
            self.release(agent, row.session_id)
            self._kill_pty(row.pty_name)
            names.add(row.pty_name)
        if names & (self._list_live_pty_names() or set[str]()):
            raise RuntimeError("A shell of the Agent is still running")
        return tuple(running)

    def next_session_index(self, agent: UUID) -> int | None:
        with self._read_tx() as conn:
            row = object_of(
                conn.execute(
                    "SELECT next_session_index FROM agent_shell_counters WHERE agent_uuid = ?",
                    (str(agent),),
                ).fetchone
            )
        return None if row is None else int(str(_row_tuple(row)[0]))

    def adopt_session_index(self, agent: UUID, next_index: int | None) -> None:
        """Keep numbering an Agent's shells where the Host it moved from stopped."""
        if next_index is None:
            return
        with self._write_tx() as conn:
            _ = conn.execute(
                "INSERT OR REPLACE INTO agent_shell_counters (agent_uuid, next_session_index) "
                "VALUES (?, ?)",
                (str(agent), next_index),
            )

    def forget(self, agent: UUID) -> None:
        with self._write_tx() as conn:
            _ = conn.execute("DELETE FROM agent_shells WHERE agent_uuid = ?", (str(agent),))
            _ = conn.execute("DELETE FROM agent_shell_counters WHERE agent_uuid = ?", (str(agent),))

    def list_active(self, agent: UUID) -> ShellSessionsListed:
        with self._read_tx() as conn:
            rows = object_sequence(conn.execute(_SELECT_ACTIVE_AGENT, (str(agent),)).fetchall())
        return ShellSessionsListed(
            sessions=tuple(_decode_row(item).to_wire() for item in rows),
            pty_socket=self.pty_socket,
        )

    def active_rows(self, agent: UUID) -> tuple[ShellSessionRow, ...]:
        now_iso = self._now().astimezone(UTC).isoformat()
        try:
            with self._read_tx() as conn:
                rows = object_sequence(
                    conn.execute(
                        """
                        SELECT agent_uuid, session_id, pty_name, label, cwd,
                               created_at, expires_at, is_background, notify_policy,
                               log_path, completion_token, completed_at, exit_code,
                               completion_delivered_at, reaped_at, released_at
                        FROM agent_shells
                        WHERE agent_uuid = ?
                          AND released_at IS NULL
                          AND reaped_at IS NULL
                          AND completed_at IS NULL
                          AND expires_at > ?
                        ORDER BY session_id ASC
                        """,
                        (str(agent), now_iso),
                    ).fetchall()
                )
        except ShellStoreUnavailableError:
            return ()
        return tuple(_decode_row(item).to_wire() for item in rows)

    def _open_shell_expiries(self) -> tuple[tuple[UUID, datetime], ...] | None:
        version = (
            self._writes.changes.version(str(self._db_path))
            if self._db_path.is_relative_to(self._writes.node.host_db.parent)
            else None
        )
        if version is not None and (cached := self._open_shell_cache.get(version)) is not None:
            return cached
        try:
            with self._read_tx() as conn:
                rows = object_sequence(
                    conn.execute(
                        """
                        SELECT agent_uuid, expires_at FROM agent_shells
                        WHERE released_at IS NULL
                          AND reaped_at IS NULL
                          AND completed_at IS NULL
                        """
                    ).fetchall()
                )
        except ShellStoreUnavailableError:
            return None
        parsed = tuple((UUID(str(row[0])), _parse_dt(str(row[1]))) for row in map(_row_tuple, rows))
        if version is not None:
            self._open_shell_cache.put(version, parsed)
        return parsed

    def active_counts(self, agents: Iterable[UUID]) -> dict[UUID, int]:
        """How many shells each of these Agents runs now, in one read; only those that run any."""
        open_rows = self._open_shell_expiries()
        if not open_rows:
            return {}
        now = self._now().astimezone(UTC)
        wanted = set(agents)
        counts: dict[UUID, int] = {}
        for agent, expires_at in open_rows:
            if agent in wanted and expires_at > now:
                counts[agent] = counts.get(agent, 0) + 1
        return counts

    def complete_background(
        self,
        agent: UUID,
        session_id: int,
        exit_code: int,
        *,
        completion_token: str | None = None,
        verify_token: bool = False,
        timed_out: bool = False,
    ) -> bool:
        now_iso = self._now().astimezone(UTC).isoformat()
        row = self._mark_completed(
            agent,
            session_id,
            exit_code,
            now_iso=now_iso,
            completion_token=completion_token,
            verify_token=verify_token,
        )
        if row.completion_delivered_at is not None:
            return _should_notify(row.notify_policy, exit_code)
        if not _should_notify(row.notify_policy, exit_code):
            self._mark_delivered(agent, session_id, now_iso)
            return False
        content = _format_completion_message(row, exit_code, timed_out=timed_out)
        self._deliver_system_inbox(agent, session_id, content)
        self._mark_delivered(agent, session_id, now_iso)
        return True

    def _mark_completed(
        self,
        agent: UUID,
        session_id: int,
        exit_code: int,
        *,
        now_iso: str,
        completion_token: str | None,
        verify_token: bool,
    ) -> _StoredShell:
        with self._write_tx() as conn:
            cursor = conn.execute(_SELECT_BACKGROUND_ONE, (str(agent), session_id))
            raw = object_of(cursor.fetchone)
            if raw is None:
                raise ShellNotFoundError(f"background shell {session_id} not found")
            row = _decode_row(raw)
            if verify_token and (
                completion_token is None
                or row.completion_token is None
                or not secrets.compare_digest(row.completion_token, completion_token)
            ):
                raise PermissionError("background shell completion token is invalid")
            if row.completed_at is None:
                _ = conn.execute(
                    """
                    UPDATE agent_shells
                    SET completed_at = ?, exit_code = ?
                    WHERE agent_uuid = ? AND session_id = ?
                    """,
                    (now_iso, exit_code, str(agent), session_id),
                )
        return row

    def _mark_delivered(self, agent: UUID, session_id: int, now_iso: str) -> None:
        with self._write_tx() as conn:
            _ = conn.execute(
                """
                UPDATE agent_shells
                SET completion_delivered_at = COALESCE(completion_delivered_at, ?)
                WHERE agent_uuid = ? AND session_id = ?
                """,
                (now_iso, str(agent), session_id),
            )

    def _deliver_system_inbox(self, agent: UUID, session_id: int, content: str) -> None:
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            request = InboundRequest(
                agent=agent,
                principal=OriginPrincipal("system"),
                operation_key=OperationKey(f"shell-bg-complete:{session_id}"),
                kind=InboxKind.BACKGROUND_TASK,
                content=content,
            )
            receipt = sqlite_store.read_receipt(
                conn, agent, request.principal, request.operation_key
            )
            decision = decide_inbound(receipt, request)
            if isinstance(decision, Insert):
                _ = sqlite_store.insert_inbound(conn, request, digest=decision.digest)

    def _open_rows(self) -> tuple[_StoredShell, ...]:
        with self._read_tx() as conn:
            rows = object_sequence(conn.execute(_SELECT_OPEN).fetchall())
        return tuple(_decode_row(item) for item in rows)

    def _mark_reaped(self, agent: UUID, session_id: int, now_iso: str) -> None:
        with self._write_tx() as conn:
            _ = conn.execute(
                """
                UPDATE agent_shells
                SET reaped_at = COALESCE(reaped_at, ?)
                WHERE agent_uuid = ? AND session_id = ?
                """,
                (now_iso, str(agent), session_id),
            )

    def _list_live_pty_names(self) -> set[str] | None:
        try:
            backend = self._pty_backend()
            if not backend.service_available():
                return None
            return set(backend.list_sessions())
        except (OSError, RuntimeError):
            return None

    def _kill_pty(self, pty_name: str) -> None:
        with suppress(OSError, RuntimeError):
            _ = self._pty_backend().kill_session(pty_name, graceful=False)

    def sweep_once(self) -> int:
        """Settle every shell that ended. One Agent whose database takes no notice now keeps its
        shell open for a later sweep and does not hold up the others."""
        open_rows = self._open_rows()
        if not open_rows:
            return 0
        now = self._now().astimezone(UTC)
        live = self._list_live_pty_names()
        handled = 0
        for row in open_rows:
            try:
                handled += self._sweep_row(row, now=now, live=live)
            except ShellStoreUnavailableError:
                raise
            except NotCurrentHostError as error:
                _log.debug("Shell %s of agent %s waits: %s", row.session_id, row.agent, error)
            except Exception:
                _log.warning(
                    "Shell %s of agent %s is not settled", row.session_id, row.agent, exc_info=True
                )
        return handled

    def _sweep_row(self, row: _StoredShell, *, now: datetime, live: set[str] | None) -> bool:
        if row.is_background and self._sweep_background_row(row, now=now, live=live):
            return True
        if row.completed_at is None and row.expires_at <= now:
            self._reap_expired_row(row, now=now)
            return True
        return self._release_orphan_row(row, now=now, live=live)

    def _sweep_background_row(
        self, row: _StoredShell, *, now: datetime, live: set[str] | None
    ) -> bool:
        if row.completed_at is not None and row.completion_delivered_at is None:
            code = 0 if row.exit_code is None else row.exit_code
            _ = self.complete_background(row.agent, row.session_id, code)
            return True
        if row.completed_at is not None:
            return False
        marker_code = _read_exit_marker(row.log_path)
        if marker_code is not None:
            _ = self.complete_background(row.agent, row.session_id, marker_code)
            if live is not None and row.pty_name in live:
                self._kill_pty(row.pty_name)
            return True
        if live is not None and row.pty_name not in live and now - row.created_at > _STARTUP_WINDOW:
            late_code = _read_exit_marker(row.log_path)
            _ = self.complete_background(
                row.agent, row.session_id, 1 if late_code is None else late_code
            )
            return True
        return False

    def _reap_expired_row(self, row: _StoredShell, *, now: datetime) -> None:
        self._kill_pty(row.pty_name)
        self._mark_reaped(row.agent, row.session_id, now.isoformat())
        if row.is_background and row.completion_delivered_at is None:
            with suppress(NotCurrentHostError, OSError, SQLiteError):
                _ = self.complete_background(row.agent, row.session_id, 124, timed_out=True)

    def _release_orphan_row(
        self, row: _StoredShell, *, now: datetime, live: set[str] | None
    ) -> bool:
        if (
            not row.is_background
            and row.completed_at is None
            and live is not None
            and row.pty_name not in live
            and now - row.created_at > _STARTUP_WINDOW
        ):
            self.release(row.agent, row.session_id)
            return True
        return False

    async def serve(
        self, stop: asyncio.Event, up: Callable[[], None], *, interval_s: float = 2.0
    ) -> None:
        """Open the store, say so through `up`, and settle ended shells until `stop`; raises when
        the store fails, and serving again opens it again."""
        await asyncio.to_thread(self.open)
        up()
        while not stop.is_set():
            _ = await asyncio.to_thread(self.sweep_once)
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(stop.wait(), timeout=interval_s)
