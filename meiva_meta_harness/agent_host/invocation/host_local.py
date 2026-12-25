from __future__ import annotations

import json
import logging
from collections.abc import Callable, Container, Generator, Mapping, MutableSet, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from threading import Condition, Lock
from typing import Literal, Protocol, Self
from uuid import UUID

from base.agents.messages.envelope import REPLY_SOURCE, validate_source
from base.agents.messages.inbound import InboundPeer
from base.agents.messages.reply_intent import parse_reply_visibility, resolve_agent_reply
from base.api_contracts.conversation.inbox_kind import DELIVERABLE_INBOX_KINDS, InboxKind
from base.api_contracts.conversation.quote import host_chat_quote
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.identity import parse_agent_uuid
from base.api_contracts.runtime_locators import RecordHarness
from base.daemon.health import RouteHandler
from base.db.sqlite.schema import DEFAULT_POOL_MAX_CONNECTIONS, SqliteWritePool, ensure_database
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.system_note import unwrap_system_note
from base.log import logger
from base.packages.skills.names import match_key
from meiva_meta_harness.agent_host.invocation.hosted.rows import (
    Hosted,
    RosterFlags,
    Runner,
    read_alias,
    read_hosted,
    read_links,
    read_roster_flags,
    read_roster_registry,
    reconcile_roster_flags,
    write_roster_flags,
)
from meiva_meta_harness.agent_host.invocation.hosted_memory import HostedMemory
from meiva_meta_harness.agent_host.invocation.roster_changes import Changes, WatchedSet
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.domain.inbox import sqlite_store
from meiva_meta_harness.domain.inbox.awaited_reply import AWAITS_REPLY
from meiva_meta_harness.domain.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    AgentMovingError,
    DeliveryResult,
    HostFacts,
    HostWake,
    InboundRequest,
    Insert,
    NotCurrentHostError,
    OriginPrincipal,
    decide_inbound,
    host_admits,
    require_inbound_authority,
)
from meiva_meta_harness.domain.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_received_times,
)
from meiva_meta_harness.domain.peer_contract.trust import PeerContractError
from meiva_meta_harness.domain.upload_delivery.host_attachments import inbound_attachments
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

type SenderLookup = Callable[[UUID], tuple[str | None, int | None]]


class TurnResultLike(Protocol):
    @property
    def harness(self) -> RecordHarness | Literal["meiva"]: ...

    @property
    def session_id(self) -> str: ...

    @property
    def provider_turn_id(self) -> str: ...

    def model_dump_json(self) -> str: ...


def _principal_source(principal: OriginPrincipal) -> str:
    if principal == EXTERNAL_MCP_PRINCIPAL:
        return "external_agent:mcp"
    if principal.value.startswith("external:"):
        return f"agent:{principal.value.removeprefix('external:')}"
    return principal.value


def inbound_source(fact: HostInboundFact) -> str:
    """The envelope source the Agent reads this message under."""
    principal = fact.receipt.principal
    key = fact.receipt.operation_key.value
    match fact.kind:
        case InboxKind.USER:
            source = "user"
        case InboxKind.QUESTION_ANSWER:
            source = REPLY_SOURCE
        case InboxKind.PEER:
            source = _principal_source(principal)
        case InboxKind.SCHEDULE if principal.is_host_schedule():
            ident = inbound_schedule_id(key, owner="node")
            source = f"schedule:{ident}" if ident is not None else "system:schedule"
        case InboxKind.SCHEDULE:
            source = principal.value
        case InboxKind.BACKGROUND_TASK:
            source = f"shell:{key.removeprefix('shell-bg-complete:')}"
        case InboxKind.REPLY_VISIBILITY:
            source = "system:reply_visibility"
        case InboxKind.SYSTEM_NOTICE:
            source = "system"
        case InboxKind.HARNESS_HANDOFF:
            source = "system:harness_switch"
        case InboxKind.RETIRED:
            raise ValueError("A retired message type is never delivered")
    validate_source(source)
    return source


def inbound_schedule_id(operation_key: str, *, owner: str) -> str | None:
    # The schedule engine's operation key binds the fire to the principal's scope.
    match operation_key.split(":", 3):
        case ["schedule", scope, ident, _] if (
            scope == owner and ident.isascii() and ident.isdecimal()
        ):
            return ident
        case _:
            return None


def inbound_peer_for(
    source: str, lookup: SenderLookup | None, fact: HostInboundFact
) -> InboundPeer | None:
    if not source.startswith("agent:"):
        return None
    ident = source.removeprefix("agent:")
    label, alias = None, None
    if lookup is not None and not ident.isdecimal():
        try:
            label, alias = lookup(UUID(ident))
        except (OSError, SQLiteError) as error:
            logger.warning("MMH peer display facts unavailable: {}", type(error).__name__)
    return InboundPeer(
        alias, label, inbound_schedule_id(fact.receipt.operation_key.value, owner=ident)
    )


def inbound_content(fact: HostInboundFact) -> str:
    # Host stop notes already carry the outer tags in their authoritative inbox content.
    return (
        unwrap_system_note(fact.content)
        if fact.receipt.principal.value == "system"
        else fact.content
    )


def is_compact_composer_command(content: str) -> bool:
    stripped = content.strip()
    if not stripped.startswith("/"):
        return False
    name = stripped[1:]
    return bool(name) and not any(part.isspace() for part in name) and match_key(name) == "compact"


def inbound_received_at(conn: Connection, inbox_id: int) -> datetime | None:
    stamp = read_inbound_received_times(conn, (inbox_id,)).get(inbox_id)
    return None if stamp is None else datetime.fromisoformat(stamp)


@dataclass(frozen=True, slots=True)
class PreviousTurn:
    """The agent's last completed projected turn, as a driver sees it."""

    result: TurnResultLike
    reply: str | None = None


@dataclass(frozen=True, slots=True)
class HarnessTurn:
    """One delivery batch: its combined key and the ordered inbox rows it carries."""

    key: str
    members: tuple[HostInboundFact, ...]
    previous: PreviousTurn | None = None
    sender_lookup: SenderLookup | None = None
    opening_notes: tuple[OpeningNote, ...] = ()
    handoff: HostInboundFact | None = None
    hosted_context: HostedMemory | None = None

    def __post_init__(self) -> None:
        if not self.key.strip():
            raise ValueError("A delivered harness turn needs a key")
        if not self.members:
            raise ValueError("A delivered harness turn needs at least one inbox input")

    @property
    def agent(self) -> UUID:
        return self.members[0].receipt.agent

    @property
    def inbound(self) -> HostInboundFact:
        return self.members[0]


_log = logging.getLogger(__name__)


class ClientOwnedError(PermissionError): ...


def require_host_runner(hosted: Hosted) -> None:
    if hosted.runner is not Runner.HOST:
        raise ClientOwnedError("The current session is owned by the attached client")


_NOT_THE_RUNNER: dict[Runner, str] = {
    Runner.BRIDGE: "The caller has no claimed session here",
    Runner.CLOUD: "The caller is not a cloud Agent here",
}


def validate_client_input(request: InboundRequest) -> None:
    payload: object = (
        {} if request.payload_json is None else object_of(json.loads, request.payload_json)
    )
    if (
        request.kind not in DELIVERABLE_INBOX_KINDS
        or not is_object_dict(payload)
        or payload.keys() - {"quote", "attachments", AWAITS_REPLY}
    ):
        raise ValueError("An attached Antigravity session accepts text chat only")
    _ = inbound_attachments(request.payload_json)
    _ = host_chat_quote(request.payload_json)


class CommitGate:
    """Writer-preferring shared/exclusive host commit gate.

    Strict lock hierarchy:
    - Rank 1: `CommitGate` — exclusive (`with gate:`) for `host.db` / host-wide writes and test
      barriers; shared (`with gate.shared():`) for per-agent `agent.db` transactions.
    - Rank 2: `AgentLocks` — per-agent mutex serializing every read/write/pause of one Agent.

    Callers holding Rank 2 without Rank 1 (such as `pause(agent)`) never acquire Rank 1, so
    deadlock between `CommitGate` and `AgentLocks` is impossible by construction.
    """

    def __init__(self) -> None:
        self._cond = Condition(Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def __enter__(self) -> Self:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    _ = self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        return self

    def __exit__(self, *_exc: object) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()

    @contextmanager
    def shared(self) -> Generator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                _ = self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()


def shared_commit_gate(gate: AbstractContextManager[object]) -> AbstractContextManager[object]:
    """Use shared mode when `gate` is a `CommitGate`; fall back to exclusive for test locks."""
    return gate.shared() if isinstance(gate, CommitGate) else gate


class _AgentLockEntry:
    __slots__ = ("lock", "waiters")

    def __init__(self) -> None:
        self.lock = Lock()
        self.waiters = 0


class AgentLocks:
    """Per-agent mutex table with deterministic refcounted eviction (zero idle-agent growth)."""

    def __init__(self) -> None:
        self._guard = Lock()
        self._entries: dict[UUID, _AgentLockEntry] = {}

    @contextmanager
    def hold(self, agent: UUID) -> Generator[None]:
        with self._guard:
            entry = self._entries.get(agent)
            if entry is None:
                entry = _AgentLockEntry()
                self._entries[agent] = entry
            entry.waiters += 1
        acquired = False
        try:
            _ = entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            with self._guard:
                entry.waiters -= 1
                if entry.waiters == 0:
                    del self._entries[agent]


def read_agent_roster_flags(conn: Connection) -> RosterFlags:
    """Read `(user_shown, has_enabled_schedule)` from one open `agent.db` connection."""
    shown = (
        object_of(
            conn.execute(
                "SELECT 1 FROM user_chat_visibility WHERE singleton = 1 AND hidden = 0"
            ).fetchone
        )
        is not None
    )
    scheduled = (
        object_of(conn.execute("SELECT 1 FROM schedules WHERE enabled = 1 LIMIT 1").fetchone)
        is not None
    )
    return shown, scheduled


@dataclass(frozen=True, slots=True)
class HostLocalNode:
    agent_state_dir: Path
    host_db: Path
    cluster_id: str
    known_hosts: frozenset[str]
    local_node: str
    darwin: bool
    timeout_s: float
    commit_gate: AbstractContextManager[object]
    write_pool_max_connections: int = DEFAULT_POOL_MAX_CONNECTIONS

    def __post_init__(self) -> None:
        if self.write_pool_max_connections < 1:
            raise ValueError("write_pool_max_connections must be at least 1")


@dataclass(frozen=True, slots=True)
class CachedRosterRow[Row]:
    version: int
    row: Row | None


class VersionedValue[Value]:
    """One value cached until `Changes.version(database)` differs."""

    def __init__(self) -> None:
        self._version: int | None = None
        self._value: Value | None = None
        self._lock = Lock()

    def get(self, version: int) -> Value | None:
        with self._lock:
            return self._value if self._version == version else None

    def put(self, version: int, value: Value) -> None:
        with self._lock:
            if self._version is None or version >= self._version:
                self._version = version
                self._value = value


# meiva:note
# A roster reader's memory of each agent.db, good until the Host hears a commit to that database
# (`Changes.version`). Asking the files instead takes two calls per Agent, and beside a thread that
# parses a long record each call waits for the interpreter lock again: a list of a thousand
# unchanged Agents then took over four seconds. The version is taken before the read, so a write
# racing the read costs one more read, never a stale row. What another process writes to an agent.db
# is not heard: it shows after the Host's own next commit to that database, or a restart.
class RosterCache[Row]:
    def __init__(self) -> None:
        self._rows: dict[UUID, CachedRosterRow[Row]] = {}
        self._lock = Lock()

    def get(self, agent: UUID, version: int) -> CachedRosterRow[Row] | None:
        with self._lock:
            hit = self._rows.get(agent)
        return hit if hit is not None and hit.version == version else None

    def get_many(
        self, agents: Sequence[UUID], versions: Sequence[int | None]
    ) -> dict[UUID, CachedRosterRow[Row]]:
        with self._lock:
            return {
                agent: hit
                for agent, version in zip(agents, versions, strict=True)
                if version is not None
                and (hit := self._rows.get(agent)) is not None
                and hit.version == version
            }

    def put(self, agent: UUID, version: int, row: Row | None) -> None:
        with self._lock:
            self._rows[agent] = CachedRosterRow(version, row)

    def put_many(self, updates: Sequence[tuple[UUID, int, Row | None]]) -> None:
        if not updates:
            return
        with self._lock:
            for agent, version, row in updates:
                self._rows[agent] = CachedRosterRow(version, row)


@dataclass(frozen=True, slots=True)
class NotStarted:
    """Why a Host does not run an Agent of its registry."""

    reason: str
    readable: bool = True
    """False when its database did not open at start: this Host then leaves the file alone."""


def not_started(agent: UUID, node: str, why: NotStarted | None) -> NotCurrentHostError:
    """Why `node`, whose registry has `agent`, does not serve it."""
    known = "" if why is None else f": {why.reason}"
    return NotCurrentHostError(f"agent {agent} is on Host {node}, which has not started it{known}")


def admit_started(
    started: Container[UUID],
    unstarted: Mapping[UUID, NotStarted],
    node: str,
    user: OriginPrincipal,
) -> Callable[[OriginPrincipal, UUID], bool]:
    """`HostLocalWrites.admit_inbound` of a Host that runs the `started` Agents: an Agent it has
    and did not start refuses with that reason, whoever sends."""

    def admit(principal: OriginPrincipal, agent: UUID) -> bool:
        if agent not in started:
            raise not_started(agent, node, unstarted.get(agent))
        return host_admits(principal, user=user)

    return admit


@dataclass(frozen=True, slots=True)
class HostLocalWrites:
    node: HostLocalNode
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: HostWake
    hint_client: Callable[[UUID], None] | None = None
    notify_delivery: Callable[[UUID, int], None] | None = None
    paused: MutableSet[UUID] = field(default_factory=set[UUID])
    """Agents being moved to another Host: they stay readable and take no writes."""
    unstarted: dict[UUID, NotStarted] = field(default_factory=dict[UUID, NotStarted])
    """The active Agents of this Host that it could not start, each alone."""
    changes: Changes = field(default_factory=Changes)
    """What the user's Agent list is built from changed; in memory, so everyone here has it."""
    _registry_cache: VersionedValue[
        tuple[dict[UUID, Hosted], dict[UUID, UUID], dict[UUID, UUID], dict[UUID, RosterFlags]]
    ] = field(default_factory=VersionedValue, init=False, repr=False, compare=False)
    _agent_locks: AgentLocks = field(
        default_factory=AgentLocks, init=False, repr=False, compare=False
    )
    _agent_write_pool: SqliteWritePool = field(init=False, repr=False, compare=False)
    _flags_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)
    _flags_state: list[bool] = field(
        default_factory=lambda: [False], init=False, repr=False, compare=False
    )
    _roster_flags: dict[UUID, RosterFlags] = field(
        default_factory=dict[UUID, RosterFlags], init=False, repr=False, compare=False
    )
    _roster_flag_seq: dict[UUID, int] = field(
        default_factory=dict[UUID, int], init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "paused", WatchedSet(self.changes.mark, self.paused))
        object.__setattr__(
            self,
            "_agent_write_pool",
            SqliteWritePool(AGENT_DB, max_connections=self.node.write_pool_max_connections),
        )

    @contextmanager
    def agent_gate(self, agent: UUID) -> Generator[None]:
        """Acquire Rank 1 shared commit gate, then Rank 2 per-agent mutex."""
        with shared_commit_gate(self.node.commit_gate), self._agent_locks.hold(agent):
            yield

    def close(self) -> None:
        """Close idle pooled `agent.db` write connections."""
        self._agent_write_pool.close()

    def pause(self, agent: UUID) -> None:
        # Rank 2 only (never Rank 1): waits for any in-flight write for this Agent, marks it
        # paused, and closes its pooled handle without deadlocking Rank 1 exclusive callers.
        with self._agent_locks.hold(agent):
            self.paused.add(agent)
            database = self.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
            self._agent_write_pool.evict(database)

    def require_not_moving(self, agent: UUID) -> None:
        if agent not in self.paused:
            return
        hosted = self.read_hosted((agent,)).get(agent)
        target = None if hosted is None else hosted.moving_to
        if target is None:  # Not committed yet: the move ends by itself.
            raise AgentMovingError(
                f"agent {agent} is being moved to another Host; try again shortly"
            )
        raise AgentMovingError(
            f"agent {agent} is moving to Host {target} and the move is not finished: run "
            f"`meiva agents transfer {agent} --to {target}` to finish it, or "
            f"`meiva agents transfer {agent} --cancel` to keep it where it is"
        )

    def not_started(self, agent: UUID) -> NotCurrentHostError:
        return not_started(agent, self.node.local_node, self.unstarted.get(agent))

    def is_known_host(self, node: str) -> bool:
        return node in self.node.known_hosts

    def require_known_host(self, node: str) -> None:
        if node not in self.node.known_hosts:
            raise PeerContractError(f"host {node!r} is not a known cluster host")

    def read_hosted(self, agents: Sequence[UUID]) -> dict[UUID, Hosted]:
        with HOST_DB.read(self.node.host_db, timeout_s=self.node.timeout_s) as conn:
            return read_hosted(conn, agents)

    def read_links(self) -> tuple[dict[UUID, UUID], dict[UUID, UUID]]:
        with HOST_DB.read(self.node.host_db, timeout_s=self.node.timeout_s) as conn:
            return read_links(conn)

    def read_registry(self) -> tuple[dict[UUID, Hosted], dict[UUID, UUID], dict[UUID, UUID]]:
        hosted, birth, nested, _ = self.read_registry_with_flags()
        return hosted, birth, nested

    def read_registry_with_flags(
        self,
    ) -> tuple[dict[UUID, Hosted], dict[UUID, UUID], dict[UUID, UUID], dict[UUID, RosterFlags]]:
        version = self.changes.version(str(self.node.host_db))
        if version is not None and (cached := self._registry_cache.get(version)) is not None:
            return dict(cached[0]), dict(cached[1]), dict(cached[2]), dict(cached[3])
        with HOST_DB.read(self.node.host_db, timeout_s=self.node.timeout_s) as conn:
            hosted, birth, nested = read_roster_registry(conn)
            flags = read_roster_flags(conn)
        self._merge_loaded_flags(flags)
        if version is not None:
            self._registry_cache.put(
                version, (dict(hosted), dict(birth), dict(nested), dict(flags))
            )
        return hosted, birth, nested, flags

    def _merge_loaded_flags(self, flags: Mapping[UUID, RosterFlags]) -> None:
        with self._flags_lock:
            for agent, value in flags.items():
                if agent not in self._roster_flag_seq:
                    self._roster_flags[agent] = value
            self._flags_state[0] = True

    def _ensure_flags_loaded(self) -> None:
        with self._flags_lock:
            if self._flags_state[0]:
                return
        with HOST_DB.read(self.node.host_db, timeout_s=self.node.timeout_s) as conn:
            flags = read_roster_flags(conn)
        self._merge_loaded_flags(flags)

    def _next_flag_seq(self, agent: UUID) -> int:
        with self._flags_lock:
            seq = self._roster_flag_seq.get(agent, 0) + 1
            self._roster_flag_seq[agent] = seq
            return seq

    def _sync_roster_flags(self, agent: UUID, flags: RosterFlags, *, seq: int) -> None:
        self._ensure_flags_loaded()
        with self._flags_lock:
            if seq < self._roster_flag_seq.get(agent, 0):
                return
            current = self._roster_flags.get(agent, (False, False))
            if current == flags:
                return
        # Acquire Rank 1 exclusive outside `_agent_locks` and `_flags_lock`.
        with self.node.commit_gate:
            with self._flags_lock:
                if seq < self._roster_flag_seq.get(agent, 0):
                    return
                if self._roster_flags.get(agent, (False, False)) == flags:
                    return
            with HOST_DB.write(
                self.node.host_db, darwin=self.node.darwin, timeout_s=self.node.timeout_s
            ) as conn:
                write_roster_flags(conn, agent, flags)
            with self._flags_lock:
                if seq >= self._roster_flag_seq.get(agent, 0):
                    if flags == (False, False):
                        _ = self._roster_flags.pop(agent, None)
                    else:
                        self._roster_flags[agent] = flags

    def sync_roster_flags(self, agent: UUID) -> None:
        """Refresh `host_agent_roster_flags` from `agent.db` (e.g., after transfer placement)."""
        database = self.agent_database(agent)
        flags: RosterFlags | None = None
        seq = 0
        with (
            self.agent_gate(agent),
            AGENT_DB.read_if_installed(database, timeout_s=self.node.timeout_s) as conn,
        ):
            if conn is not None:
                flags = read_agent_roster_flags(conn)
                seq = self._next_flag_seq(agent)
        if flags is not None:
            self._sync_roster_flags(agent, flags, seq=seq)

    def reconcile_roster_flags(self, observed: Mapping[UUID, RosterFlags]) -> None:
        """Reconcile `host_agent_roster_flags` at boot for all scanned existing `agent.db` files."""
        with self.node.commit_gate:
            with HOST_DB.read(self.node.host_db, timeout_s=self.node.timeout_s) as conn:
                existing = read_roster_flags(conn)
            diffs = {
                agent: flags
                for agent, flags in observed.items()
                if existing.get(agent, (False, False)) != flags
            }
            if diffs:
                with HOST_DB.write(
                    self.node.host_db, darwin=self.node.darwin, timeout_s=self.node.timeout_s
                ) as conn:
                    reconcile_roster_flags(conn, diffs)
            with self._flags_lock:
                for agent, flags in observed.items():
                    if agent not in self._roster_flag_seq:
                        if flags == (False, False):
                            _ = self._roster_flags.pop(agent, None)
                        else:
                            self._roster_flags[agent] = flags
                self._flags_state[0] = True

    def hosts(self, agent: UUID) -> bool:
        """Whether this host has `agent`."""
        return agent in self.read_hosted((agent,))

    def require_active(self, agent: UUID) -> Hosted:
        hosted = self.read_hosted((agent,)).get(agent)
        if hosted is None:
            raise NotCurrentHostError(f"agent {agent} is not on this host")
        if not hosted.active:
            raise NotCurrentHostError(f"agent {agent} is not active on this host")
        return hosted

    def require_runner(self, agent: UUID, runner: Runner) -> None:
        """Refuse unless `runner`, a client of this host's, runs the active Agent."""
        if self.require_active(agent).runner is not runner:
            raise PermissionError(_NOT_THE_RUNNER[runner])

    def read_roster_snapshots[Row](
        self,
        agents: Sequence[UUID],
        project: Callable[[UUID, Connection, Hosted], Row | None],
        *,
        cache: RosterCache[Row] | None = None,
    ) -> Generator[Row]:
        """Each local Agent's projected row; a read path, so it never migrates a database.

        With `cache`, an agent.db is opened only when it changed since the cached read, so a roster
        over thousands of finished workers touches no file of theirs.
        `project` must then depend only on the database and on facts fixed for the Agent.
        """
        if agents:
            for _, row in self.read_keyed(agents, project, cache, self.read_hosted(agents)):
                yield row

    def read_keyed[Row](
        self,
        agents: Sequence[UUID],
        project: Callable[[UUID, Connection, Hosted], Row | None],
        cache: RosterCache[Row] | None,
        rows: Mapping[UUID, Hosted],
    ) -> Generator[tuple[UUID, Row]]:
        """`read_roster_snapshots` over registry rows already read, with each Agent's ID."""
        if not agents:
            return
        state = str(self.node.agent_state_dir)
        # Snapshot every version before reading any database, so a racing write only causes
        # one extra read on the next pass, never a stale cached row.
        versions = self.changes.versions([f"{state}/{agent}/agent.db" for agent in agents])
        hits = {} if cache is None else cache.get_many(agents, versions)
        updates: list[tuple[UUID, int, Row | None]] = []
        try:
            for agent, version in zip(agents, versions, strict=True):
                found = rows.get(agent)
                if found is None:
                    continue
                if agent in hits:
                    row = hits[agent].row
                else:
                    try:
                        row = self._read_roster_row(
                            agent, self.agent_database(agent), found, project
                        )
                    except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
                        _log.debug(
                            "Roster snapshot unavailable for agent %s: %s",
                            agent,
                            type(error).__name__,
                        )
                        continue
                    if cache is not None and version is not None:
                        updates.append((agent, version, row))
                if row is not None:
                    yield agent, row
        finally:
            if cache is not None and updates:
                cache.put_many(updates)

    def _read_roster_row[Row](
        self,
        agent: UUID,
        database: Path,
        hosted: Hosted,
        project: Callable[[UUID, Connection, Hosted], Row | None],
    ) -> Row | None:
        with AGENT_DB.read_if_installed(database, timeout_s=self.node.timeout_s) as conn:
            if conn is None:
                raise NotCurrentHostError(f"agent {agent} has no database yet")
            return project(agent, conn, hosted)

    def activate(self, agent: UUID) -> None:
        with self.agent_gate(agent):
            ensure_database(
                self.agent_database(agent),
                AGENT_DB,
                darwin=self.node.darwin,
                timeout_s=self.node.timeout_s,
            )

    @contextmanager
    def read_agent(self, agent: UUID) -> Generator[Connection]:
        """One Agent's database without the commit gate or registry check, for a read that may
        run inside a turn transaction."""
        with AGENT_DB.read(self.agent_database(agent), timeout_s=self.node.timeout_s) as conn:
            yield conn

    def accept(self, request: InboundRequest) -> DeliveryResult:
        with self.local_turn_transaction(request.agent, write=True) as (conn, hosted):
            result = self.stage_inbound(conn, request, target=request.agent, hosted=hosted)
        self.announce_inbound(
            request.agent, inserted=result.inserted, inbox_id=result.receipt.inbox_id
        )
        return result

    # meiva:note
    # Store a system notice in an Agent's inbox and wake its lane: the lane decides from the row
    # itself whether the notice opens a turn, so a quiet notice is shown at once and waits for a
    # turn that other input opens, also after a Host restart. A running turn takes it at its next
    # tool-call boundary. An external session's client is not told, so it is not woken either.
    def store_notice(self, request: InboundRequest) -> DeliveryResult:
        if request.kind is not InboxKind.SYSTEM_NOTICE:
            raise ValueError("only a system notice goes through store_notice")
        database = self.agent_database(request.agent)
        with self.agent_gate(request.agent):
            hosted = self.require_active(request.agent)
            self.require_not_moving(request.agent)
            with self._agent_write_pool.write(
                database, darwin=self.node.darwin, timeout_s=self.node.timeout_s
            ) as conn:
                result = self.stage_inbound(conn, request, target=request.agent, hosted=hosted)
        if result.inserted:
            if self.notify_delivery is not None:
                self.notify_delivery(request.agent, result.receipt.inbox_id)
            self.waker.wake(request.agent)
        return result

    def announce_inbound(self, agent: UUID, *, inserted: bool, inbox_id: int) -> None:
        if inserted and self.hint_client is not None:
            self.hint_client(agent)
        if inserted and self.notify_delivery is not None:
            self.notify_delivery(agent, inbox_id)

    def client_owned(self, agent: UUID) -> bool:
        return self.require_active(agent).runner is not Runner.HOST

    def peer_inbound_receipt(
        self,
        request: InboundRequest,
        *,
        commit: bool,
        before_commit: Callable[[Connection], None] | None = None,
    ) -> DeliveryResult | None:
        transaction = self.local_turn_transaction(request.agent, write=commit)
        with transaction as (conn, hosted):
            if not commit:
                return sqlite_store.read_inbound_replay(conn, request)
            result = self.stage_inbound(conn, request, target=request.agent, hosted=hosted)
            if before_commit is not None and result.inserted:
                before_commit(conn)
        self.announce_inbound(
            request.agent, inserted=result.inserted, inbox_id=result.receipt.inbox_id
        )
        return result

    @contextmanager
    def local_turn_transaction(
        self, agent: UUID, *, write: bool
    ) -> Generator[tuple[Connection, Hosted]]:
        """One transaction on the database of an Agent this host has and runs as active."""
        database = self.agent_database(agent)
        flags_after: RosterFlags | None = None
        flag_seq = 0
        with self.agent_gate(agent):
            hosted = self.require_active(agent)
            if not database.is_file():
                raise NotCurrentHostError(f"agent {agent} has no database on this host")
            if write:
                self.require_not_moving(agent)
            transaction = (
                self._transaction(agent)
                if write
                else AGENT_DB.read(database, timeout_s=self.node.timeout_s)
            )
            with transaction as conn:
                yield conn, hosted
                if write:
                    flags_after = read_agent_roster_flags(conn)
                    flag_seq = self._next_flag_seq(agent)
        if flags_after is not None:
            self._sync_roster_flags(agent, flags_after, seq=flag_seq)

    # meiva:note
    # One connection to an agent's `agent.db` for the schedule engine. It raises, as
    # `local_turn_transaction` does, unless this host runs the Agent.
    @contextmanager
    def schedule_connection(self, agent: UUID, *, write: bool) -> Generator[Connection]:
        with self.local_turn_transaction(agent, write=write) as (conn, _):
            yield conn

    def stage_inbound(
        self,
        conn: Connection,
        request: InboundRequest,
        *,
        target: UUID,
        hosted: Hosted | None = None,
    ) -> DeliveryResult:
        current = self.require_active(target) if hosted is None else hosted
        facts = HostFacts(target, self.admit_inbound(request.principal, target))
        require_inbound_authority(request, facts=facts)
        receipt = sqlite_store.read_receipt(conn, target, request.principal, request.operation_key)
        decision = decide_inbound(receipt, request)
        if not isinstance(decision, Insert):
            return DeliveryResult(decision.receipt, inserted=False)
        if current.runner is Runner.BRIDGE:
            validate_client_input(request)
        return DeliveryResult(
            sqlite_store.insert_inbound(
                conn,
                request,
                digest=decision.digest,
                sender_alias=self._sender_alias(request.principal),
            ),
            inserted=True,
        )

    def _sender_alias(self, principal: OriginPrincipal) -> int | None:
        """The number of the Agent that sent a message; it is stored with the message, and the
        sender's name, which can change, is not."""
        kind, _, sender = principal.value.partition(":")
        if kind != "agent":
            return None
        with HOST_DB.read(self.node.host_db, timeout_s=self.node.timeout_s) as conn:
            return read_alias(conn, sender)

    def database_placed(self, agent: UUID) -> None:
        """Say that the Agent's database file is another one now, which no commit tells."""
        database = self.agent_database(agent)
        self._agent_write_pool.evict(database)
        self.changes.mark(database)

    # meiva:note
    # The one way to the file of an Agent's database. Every read and write of the Host asks here, so
    # a database that did not open at start is touched by nothing until a Host start opens it.
    def agent_database(self, agent: UUID) -> Path:
        why = self.unstarted.get(agent)
        if why is not None and not why.readable:
            raise self.not_started(agent)
        database = self.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        return database

    # meiva:note
    # Nothing looks for new inputs on its own, so a missed wake would leave an input waiting until
    # the next one. Every write to an Agent's records goes through here, and here the wake follows
    # from the row itself: whoever adds an input cannot forget it, and the lane is woken only once
    # the row can be read.
    @contextmanager
    def _transaction(self, agent: UUID) -> Generator[Connection]:
        with self._agent_write_pool.write(
            self.agent_database(agent), darwin=self.node.darwin, timeout_s=self.node.timeout_s
        ) as conn:
            before = sqlite_store.newest_inbox_id(conn)
            yield conn
            added = sqlite_store.newest_inbox_id(conn) > before
        if added:
            self.waker.wake(agent)


HOST_DB_FILENAME = "host.db"
HOST_DB_BUSY_TIMEOUT_MS = 5000
HOST_LOCAL_PREFIX = "/host-local/"


@dataclass(frozen=True, slots=True)
class HostLocalBoot:
    cluster_id: str
    known_hosts: frozenset[str]
    timeout_s: float
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: HostWake
    bind_routes: Callable[[HostLocalWrites], Mapping[tuple[str, str], RouteHandler]]
    write_pool_max_connections: int = DEFAULT_POOL_MAX_CONNECTIONS

    def __post_init__(self) -> None:
        if self.write_pool_max_connections < 1:
            raise ValueError("write_pool_max_connections must be at least 1")

    def open_writer(
        self, instance: HeldInstanceLock, *, local_node: str, darwin: bool
    ) -> HostLocalWrites:
        state = instance.claim_host_home() / "state"
        agents = state / "agents"
        host_database = state / HOST_DB_FILENAME
        if any(path.resolve() != path for path in (state, agents, host_database)):
            raise ValueError("host-local databases must belong to the locked daemon home")
        agents.mkdir(parents=True, exist_ok=True)
        node = HostLocalNode(
            agents,
            host_database,
            self.cluster_id,
            self.known_hosts,
            local_node,
            darwin=darwin,
            timeout_s=self.timeout_s,
            commit_gate=CommitGate(),
            write_pool_max_connections=self.write_pool_max_connections,
        )
        return HostLocalWrites(node, self.admit_inbound, self.waker)

    def mount(
        self, instance: HeldInstanceLock, *, local_node: str, darwin: bool
    ) -> dict[tuple[str, str], RouteHandler]:
        writes = self.open_writer(instance, local_node=local_node, darwin=darwin)
        routes = dict(self.bind_routes(writes))
        if any(not path.startswith(HOST_LOCAL_PREFIX) for _, path in routes):
            raise ValueError("host-local routes must use the /host-local/ namespace")
        return routes


def public_reply(text: str, mode: Literal["naive", "prefix"]) -> str | None:
    if mode == "prefix":
        body, visible = resolve_agent_reply(text, non_human_wake=False, delivery_mode=mode)
        return body if visible else None
    explicit = parse_reply_visibility(text)
    if explicit is not None:
        body, visible = explicit
        return body if visible else None
    return text if mode == "naive" and text.strip() else None


def public_reply_blocks(blocks: tuple[str, ...], mode: Literal["naive", "prefix"]) -> str | None:
    if mode == "naive":
        return public_reply("\n".join(blocks), mode)
    return (
        "\n".join(body for block in blocks if (body := public_reply(block, mode)) is not None)
        or None
    )
