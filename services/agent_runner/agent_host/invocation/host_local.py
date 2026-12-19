from __future__ import annotations

import json
import logging
from asyncio import Event
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from threading import Lock
from typing import Annotated, Literal, Protocol
from uuid import UUID

from langchain_core.messages import HumanMessage
from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.context import HostedContext
from base.agents.history.runtime_locators import RecordHarness
from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox import sqlite_store
from base.agents.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    DeliveryResult,
    HostFacts,
    HostWake,
    InboundRequest,
    Insert,
    NotCurrentHostError,
    NotHomeError,
    OriginPrincipal,
    decide_inbound,
    require_inbound_authority,
)
from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_received_times
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.messages.envelope import REPLY_SOURCE, validate_source
from base.agents.messages.inbound import InboundPeer
from base.agents.messages.quote import host_chat_quote
from base.agents.messages.reply_intent import parse_reply_visibility, resolve_agent_reply
from base.agents.to_user.delivery.read_state import (
    initialize_read_state,
)
from base.agents.to_user.delivery.sqlite_store import ensure_publication_schema
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.hosting import Hosting, read_hosting
from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.authority_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.daemon.health import RouteHandler
from base.db.sqlite.schemas.host import HOST_DB
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness import HarnessQuotaExhaustedError
from base.lm.system_note import unwrap_system_note
from base.log import logger
from base.packages.skills.names import match_key
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock

HARNESS_HANDOFF_KIND = "harness_handoff"
HARNESS_HANDOFF_DELIVERED_KIND = "harness_handoff_delivered"
QUOTA_WARNING_KIND = "quota_warning"
QUOTA_WARNING_PREFIX = "quota-warning:"
QUOTA_RETRY_KIND = "quota_retry"
QUOTA_RETRY_PREFIX = "quota-retry:"
CHAT_INBOUND_KINDS = frozenset({"chat", QUOTA_RETRY_KIND, HARNESS_HANDOFF_KIND})
COMPACT_PROVIDER_TURN_ID = "compact"

type SenderLookup = Callable[[UUID], tuple[str | None, int | None]]
type HostProviderStatus = Literal["refused", "permission_denied", "limit_reached"]
type HostScopeCheck = Callable[[AuthorityState], None]


class TurnResultLike(Protocol):
    @property
    def harness(self) -> RecordHarness | Literal["meiva"]: ...

    @property
    def session_id(self) -> str: ...

    @property
    def provider_turn_id(self) -> str: ...

    def model_dump_json(self) -> str: ...


class InboundTurn(Protocol):
    @property
    def sender_lookup(self) -> SenderLookup | None: ...

    @property
    def inbound(self) -> HostInboundFact: ...


class ExternalHarnessHandoff(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    from_harness: RecordHarness
    from_provider_home: Path | None = None
    inbox_id: int = Field(gt=0, le=MAX_SEQ)
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
    provider_turn_id: str = Field(min_length=1, max_length=256, pattern=r"\S")
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    alias: Annotated[int, Field(gt=0, le=MAX_SEQ)] | None = None

    @model_validator(mode="after")
    def verify_paths(self) -> ExternalHarnessHandoff:
        if self.from_provider_home is not None and not self.from_provider_home.is_absolute():
            raise ValueError("An external handoff provider home must be absolute")
        return self

    def matches_result(self, result: TurnResultLike) -> bool:
        return (
            result.harness,
            result.session_id,
            result.provider_turn_id,
        ) == (
            self.from_harness,
            self.session_id,
            self.provider_turn_id,
        ) and sha256(result.model_dump_json().encode()).hexdigest() == self.result_sha256


# meiva:note
# The inbox kind a turn of the CLI's own was written under before such turns left the inbox
# (`settlement/cli_turns.py`). A row of this kind that a host turn settled stays on the timeline as
# history; one that none did is never admitted and is not shown.
LEGACY_HARNESS_TURN_KIND = "harness_turn"


@dataclass(frozen=True, slots=True)
class QuotaWarningNote:
    text: str
    resets_at: datetime


def is_quota_warning(fact: HostInboundFact) -> bool:
    return fact.receipt.principal.value == "system" and (
        fact.kind == QUOTA_WARNING_KIND
        or fact.receipt.operation_key.value.startswith(QUOTA_WARNING_PREFIX)
    )


def _user_source(payload_json: str | None) -> str:
    if payload_json is None:
        return "user"
    payload = object_of(json.loads, payload_json)
    if is_object_dict(payload) and "source" in payload:
        if payload["source"] != REPLY_SOURCE:
            raise ValueError("Invalid user reply source")
        return REPLY_SOURCE
    return "user"


def inbound_source_from_origin(principal: OriginPrincipal, operation_key: str) -> str:
    source = principal.value
    if source == "user" or source.startswith("user:"):
        return "user"
    if source == "system" and operation_key.startswith("reply-visibility:"):
        return "system:reply_visibility"
    if source == "system" and operation_key.startswith("shell-bg-complete:"):
        return f"shell:{operation_key.removeprefix('shell-bg-complete:')}"
    if principal == EXTERNAL_MCP_PRINCIPAL:
        return "external_agent:mcp"
    if source.startswith("external:"):
        return f"agent:{source.removeprefix('external:')}"
    if principal.is_host_schedule():
        schedule_id = inbound_schedule_id(operation_key, owner="node")
        return f"schedule:{schedule_id}" if schedule_id is not None else "system:schedule"
    return source


def inbound_source(fact: HostInboundFact) -> str:
    principal = fact.receipt.principal
    if principal.value.startswith("user:"):
        source = _user_source(fact.payload_json)
    elif principal.value == "system" and fact.kind == HARNESS_HANDOFF_KIND:
        source = "system:harness_switch"
    else:
        source = inbound_source_from_origin(principal, fact.receipt.operation_key.value)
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


def inbound_peer(source: str, turn: InboundTurn) -> InboundPeer | None:
    return inbound_peer_for(source, turn.sender_lookup, turn.inbound)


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
class HarnessSteering:
    """The driver's steering door: reserve ALL pending input as one batch, or wait."""

    wake: Event
    reserve: Callable[[], HarnessTurn | None]
    acknowledge: Callable[[str], None]
    reject: Callable[[str], None]


@dataclass(frozen=True, slots=True)
class HarnessTurn:
    """One delivery batch: its combined key and the ordered inbox rows it carries."""

    key: str
    members: tuple[HostInboundFact, ...]
    previous: PreviousTurn | None = None
    sender_lookup: SenderLookup | None = None
    opening_notes: tuple[HumanMessage, ...] = ()
    handoff: HostInboundFact | None = None
    quota_warnings: tuple[QuotaWarningNote, ...] = ()
    hosted_context: HostedContext | None = None
    steering: HarnessSteering | None = None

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


class HarnessOutcomeStatus(StrEnum):
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    NOT_SUBMITTED = "not_submitted"
    FAILED = "failed"
    QUOTA_EXHAUSTED = "quota_exhausted"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class HarnessTurnOutcome:
    """What one driver run reports: the terminal status and its record/checkpoint identity."""

    status: HarnessOutcomeStatus
    harness: RecordHarness | Literal["meiva"]
    session_id: str | None = None
    provider_turn_id: str | None = None
    checkpoint_id: str | None = None
    input_keys: tuple[str, ...] = ()
    observations: tuple[object, ...] = ()
    work_steps: tuple[TimelineItem, ...] = ()
    detail: str | None = None
    quota: HarnessQuotaExhaustedError | None = None
    following: tuple[HarnessTurnOutcome, ...] = ()
    projection_gaps: tuple[object, ...] = ()


_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClientBinding:
    binding_id: str
    verifier: bytes
    cascade_id: str
    record_path: Path


def read_client_binding(conn: Connection) -> ClientBinding | None:
    # The target extension belongs only to homes with a selected client.
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_client_binding'"
        ).fetchone()
        is None
    ):
        return None
    row = object_of(
        conn.execute(
            "SELECT binding_id, verifier, cascade_id, record_path FROM host_client_binding "
            "WHERE singleton=1"
        ).fetchone
    )
    match row:
        case (str() as binding_id, bytes() as verifier, str() as cascade_id, str() as path):
            return ClientBinding(binding_id, verifier, cascade_id, Path(path))
        case None if record_free_home(conn):
            return None
        case _:
            raise ValueError("Client home is missing its binding")


class ClientOwnedError(PermissionError): ...


def record_free_home(conn: Connection) -> bool:
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_record_free_client'"
        ).fetchone()
        is None
    ):
        return False
    return (
        conn.execute("SELECT 1 FROM host_record_free_client WHERE singleton=1").fetchone()
        is not None
    )


def client_owned_home(conn: Connection) -> bool:
    return read_client_binding(conn) is not None or record_free_home(conn)


def require_managed(conn: Connection) -> None:
    if client_owned_home(conn):
        raise ClientOwnedError("The current session is owned by the attached client")


def validate_client_input(request: InboundRequest) -> None:
    payload: object = (
        {} if request.payload_json is None else object_of(json.loads, request.payload_json)
    )
    if (
        request.kind not in {"chat", "message"}
        or not request.content.strip()
        or not is_object_dict(payload)
        or payload.keys() - {"quote", "source"}
        or ("source" in payload and payload["source"] != REPLY_SOURCE)
    ):
        raise ValueError("An attached Antigravity session accepts text chat only")
    _ = host_chat_quote(request.payload_json)


@dataclass(frozen=True, slots=True)
class HostRoute:
    """Where an agent lives: its `host_node`, as this host's registry records it."""

    agent: UUID
    host_node: str


# meiva:note
# The one seam that answers "may this host write this agent": `host_node == self`, plus `active`,
# plus (for a provider-backed agent) the writer fence its turn path holds. `host_node` comes from
# `host_agent_registry`, the only placement fact. Every host-local read and write builds its
# `AuthorityState` here.
def hosted_authority(authority: AuthorityState, hosting: Hosting | None) -> AuthorityState:
    host_node = None if hosting is None else hosting.host_node
    status = (
        AuthorityStatus.ACTIVE
        if hosting is not None
        and hosting.active
        and host_node is not None
        and host_node == authority.local_node
        else None
    )
    return replace(authority, status=status, host_node=host_node)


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


type _FileStamp = tuple[int, int, int]
type DatabaseStamp = tuple[_FileStamp, _FileStamp | None]


def _file_stamp(path: Path) -> _FileStamp | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _db_stamp(database: Path) -> DatabaseStamp | None:
    main = _file_stamp(database)
    if main is None:
        return None
    return main, _file_stamp(database.with_name(f"{database.name}-wal"))


@dataclass(frozen=True, slots=True)
class CachedRosterRow[Row]:
    stamp: DatabaseStamp
    row: Row | None


# meiva:note
# A roster reader's memory of each agent.db, keyed by the database and WAL file stamps (inode,
# mtime, size). Any writer, in this process or not, changes a stamp, so a changed Agent is read
# again; an unchanged one (most of a host's thousands of finished workers) is not opened at all.
# The stamp is taken before the read, so a write racing the read costs one more read, never a
# stale row.
class RosterCache[Row]:
    def __init__(self) -> None:
        self._rows: dict[UUID, CachedRosterRow[Row]] = {}
        self._lock = Lock()

    def get(self, agent: UUID, stamp: DatabaseStamp) -> CachedRosterRow[Row] | None:
        with self._lock:
            hit = self._rows.get(agent)
        return hit if hit is not None and hit.stamp == stamp else None

    def put(self, agent: UUID, stamp: DatabaseStamp, row: Row | None) -> None:
        with self._lock:
            self._rows[agent] = CachedRosterRow(stamp, row)


@dataclass(frozen=True, slots=True)
class HostLocalWrites:
    node: HostLocalNode
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: HostWake
    hint_client: Callable[[UUID], None] | None = None
    notify_delivery: Callable[[UUID, int], None] | None = None

    def is_known_host(self, node: str) -> bool:
        return node in self.node.known_hosts

    def require_known_host(self, node: str) -> None:
        if node not in self.node.known_hosts:
            raise PeerContractError(f"host {node!r} is not a known cluster host")

    def read_route_snapshot(self, target: UUID) -> HostRoute:
        """The agent's host from the registry; `NotCurrentHostError` when it names none."""
        hosting = self.read_hosting((target,)).get(target)
        if hosting is None or hosting.host_node is None:
            raise NotCurrentHostError(f"no known host for agent {target}")
        return HostRoute(target, hosting.host_node)

    def read_hosting(self, agents: Sequence[UUID]) -> dict[UUID, Hosting]:
        with HOST_DB.read(self.node.host_db, timeout_s=self.node.timeout_s) as conn:
            return read_hosting(conn, agents)

    def read_roster_placements(
        self, agents: Sequence[UUID], cache: RosterCache[HostRoute] | None = None
    ) -> Generator[HostRoute]:
        yield from self.read_roster_snapshots(
            agents,
            lambda agent, _conn, _state: HostRoute(agent, self.node.local_node),
            cache=cache,
        )

    def read_roster_snapshots[Row](
        self,
        agents: Sequence[UUID],
        project: Callable[[UUID, Connection, AuthorityState], Row | None],
        *,
        cache: RosterCache[Row] | None = None,
    ) -> Generator[Row]:
        """Each local Agent's projected row; a read path, so it never migrates a database.

        With `cache`, an agent.db is opened only when it or its WAL changed since the cached read,
        so a roster over thousands of finished workers costs file stats, not database opens.
        `project` must then depend only on the database and on facts fixed for the Agent.
        """
        if not agents:
            return
        hosting = self.read_hosting(agents)
        for agent in agents:
            found = hosting.get(agent)
            if found is None or found.host_node != self.node.local_node:
                continue
            database = self._agent_database(agent)
            stamp = _db_stamp(database)
            if stamp is None:
                continue
            if cache is not None and (hit := cache.get(agent, stamp)) is not None:
                row = hit.row
            else:
                try:
                    row = self._read_roster_row(agent, database, found, project)
                except (NotCurrentHostError, OSError, SQLiteError, ValueError) as error:
                    _log.debug(
                        "Roster snapshot unavailable for agent %s: %s", agent, type(error).__name__
                    )
                    continue
                if cache is not None:
                    cache.put(agent, stamp, row)
            if row is not None:
                yield row

    def _read_roster_row[Row](
        self,
        agent: UUID,
        database: Path,
        hosting: Hosting,
        project: Callable[[UUID, Connection, AuthorityState], Row | None],
    ) -> Row | None:
        with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
            return project(
                agent, conn, hosted_authority(self._authority(agent).read(conn), hosting)
            )

    def activate(self, agent: UUID) -> None:
        with self.node.commit_gate, self._transaction(self._agent_database(agent)) as conn:
            authority = self._authority(agent)
            authority.create_schema(conn)
            sqlite_store.install_inbox_schema(conn)
            ensure_publication_schema(conn)
            initialize_read_state(conn)

    def accept(self, request: InboundRequest) -> DeliveryResult:
        with self._local_agent_transaction(request.agent) as (conn, _):
            result = self.stage_inbound(conn, request, target=request.agent)
        self.wake_committed_inbound(
            request.agent, inserted=result.inserted, inbox_id=result.receipt.inbox_id
        )
        return result

    def wake_committed_inbound(self, agent: UUID, *, inserted: bool, inbox_id: int) -> None:
        self.waker.wake(agent)
        if inserted and self.hint_client is not None:
            self.hint_client(agent)
        if inserted and self.notify_delivery is not None:
            self.notify_delivery(agent, inbox_id)

    def client_binding(self, agent: UUID) -> ClientBinding | None:
        with self.local_turn_transaction(agent, write=False) as (conn, _):
            return read_client_binding(conn)

    def client_owned(self, agent: UUID) -> bool:
        with self.local_turn_transaction(agent, write=False) as (conn, _):
            return client_owned_home(conn)

    def authority(self, conn: Connection, agent: UUID) -> AuthorityState:
        """The agent's authority read in `conn`, its agent.db, against the registry's host."""
        hosting = self.read_hosting((agent,)).get(agent)
        return hosted_authority(self._authority(agent).read(conn), hosting)

    def peer_inbound_receipt(
        self,
        request: InboundRequest,
        *,
        commit: bool,
        authorize: HostScopeCheck,
        before_commit: Callable[[Connection], None] | None = None,
    ) -> DeliveryResult | None:
        transaction = self.local_turn_transaction(request.agent, write=commit, authorize=authorize)
        with transaction as (conn, _):
            if not commit:
                return sqlite_store.read_inbound_replay(conn, request)
            result = self.stage_inbound(conn, request, target=request.agent)
            if before_commit is not None and result.inserted:
                before_commit(conn)
        self.wake_committed_inbound(
            request.agent, inserted=result.inserted, inbox_id=result.receipt.inbox_id
        )
        return result

    @contextmanager
    def local_turn_transaction(
        self, agent: UUID, *, write: bool, authorize: HostScopeCheck | None = None
    ) -> Generator[tuple[Connection, AuthorityState]]:
        database = self._agent_database(agent)
        with self.node.commit_gate:
            hosting = self.read_hosting((agent,)).get(agent)
            if not database.is_file():
                raise NotHomeError(agent, None if hosting is None else hosting.host_node)
            transaction = (
                self._transaction(database)
                if write
                else read_transaction(database, timeout_s=self.node.timeout_s)
            )
            with transaction as conn:
                state = hosted_authority(self._authority(agent).read(conn), hosting)
                self._require_local_head(state)
                if authorize is not None:
                    authorize(state)
                yield conn, state

    # meiva:note
    # One connection to an agent's `agent.db` for the schedule engine. It is the custody check
    # of `local_turn_transaction`: it raises unless this host holds the active agent.
    @contextmanager
    def schedule_connection(self, agent: UUID, *, write: bool) -> Generator[Connection]:
        with self.local_turn_transaction(agent, write=write) as (conn, _):
            yield conn

    @contextmanager
    def local_history_snapshot(self, agent: UUID) -> Generator[tuple[Connection, Path]]:
        database = self._agent_database(agent)
        with self.node.commit_gate:
            hosting = self.read_hosting((agent,)).get(agent)
            host_node = None if hosting is None else hosting.host_node
            if not database.is_file() or host_node != self.node.local_node:
                raise NotHomeError(agent, host_node)
            with read_transaction(database, timeout_s=self.node.timeout_s) as conn:
                yield conn, database.parent

    def stage_inbound(
        self, conn: Connection, request: InboundRequest, *, target: UUID
    ) -> DeliveryResult:
        state = self.authority(conn, target)
        self._require_local_head(state)
        facts = HostFacts(target, state.status, self.admit_inbound(request.principal, target))
        require_inbound_authority(request, facts=facts)
        receipt = sqlite_store.read_receipt(conn, target, request.principal, request.operation_key)
        decision = decide_inbound(receipt, request)
        if not isinstance(decision, Insert):
            return DeliveryResult(decision.receipt, inserted=False)
        if read_client_binding(conn) is not None:
            validate_client_input(request)
        return DeliveryResult(
            sqlite_store.insert_inbound(conn, request, digest=decision.digest),
            inserted=True,
        )

    def _require_local_head(self, state: AuthorityState) -> None:
        if state.host_node != self.node.local_node:
            raise NotHomeError(state.agent, state.host_node)
        if state.status is not AuthorityStatus.ACTIVE:
            raise NotCurrentHostError(f"agent {state.agent} is not active on this host; re-route")

    @contextmanager
    def _local_agent_transaction(self, agent: UUID) -> Generator[tuple[Connection, AuthorityState]]:
        with self.node.commit_gate:
            hosting = self.read_hosting((agent,)).get(agent)
            with self._transaction(self._agent_database(agent)) as conn:
                yield conn, hosted_authority(self._authority(agent).read(conn), hosting)

    def _agent_database(self, agent: UUID) -> Path:
        database = self.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
        if database.resolve() != database:
            raise ValueError("agent database must belong to the locked daemon home")
        return database

    def _authority(self, agent: UUID) -> AgentAuthorityStore:
        return AgentAuthorityStore(self.node.cluster_id, agent, local_node=self.node.local_node)

    def _transaction(self, database: Path) -> AbstractContextManager[Connection]:
        return write_transaction(database, darwin=self.node.darwin, timeout_s=self.node.timeout_s)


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
            commit_gate=Lock(),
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
