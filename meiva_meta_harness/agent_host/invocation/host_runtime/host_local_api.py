import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence, Set
from dataclasses import dataclass, field
from typing import Literal, Protocol, Self
from uuid import UUID

from pydantic import (
    UUID7,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)

from base.api_contracts.agent_liveness import DerivedLiveness
from base.api_contracts.conversation.live_chat import (
    LiveNodeID,
    LiveOperations,
    LiveUserAgent,
    WorkerObservation,
)
from base.api_contracts.identity import parse_agent_uuid
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    one_per_key,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import no_alias
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    AgentRecord,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    on_user_roster,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import (
    RosterFocus,
    ScopedUserCall,
    live_operations,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.lineage import (
    effective_parents,
    lineage,
    named_agents,
    nest_observations,
    nest_rows,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.scope import (
    ApplyUser,
    JSONAnswer,
    ReadAgentRows,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    RosterPassData,
    UserActivity,
    WorkerIdentity,
    not_focused,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_roster import (
    ClusterLiveness,
    ReadWorkerObservations,
    solve_agent,
    visible_roster,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.store import read_schedules, run_states
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted
from meiva_meta_harness.browser_http.contracts.receipts import AppliedAt
from meiva_meta_harness.browser_http.contracts.session import BrowserError
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction
from meiva_meta_harness.browser_http.notification_wire import NotificationSnapshot
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.trust import (
    canonical_json,
)
from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S
from meiva_meta_harness.storage.schemas.host import HOST_DB

type LocalNotificationSnapshot = Callable[[], Awaitable[NotificationSnapshot]]


_log = logging.getLogger(__name__)

# Where a user call failed: finding the Host that runs the Agent (nothing was delivered), the
# exchange with that Host (it may or may not have taken the call), or that Host's refusal.
type RefusalStage = Literal["lookup", "relay", "target"]

# Pages repeat these reads, so their 4xx answers are not recorded.
_POLLED_READS: frozenset[UserAction] = frozenset(
    {
        "timeline",
        "questions",
        "steps",
        "activity",
        "commands",
        "workspace_document",
        "workspace_files",
    }
)
_LOGGED_ERROR_CHARS = 300


def log_refused_call(
    call: ScopedUserCall, stage: RefusalStage, answer: JSONAnswer, *, cause: str | None = None
) -> None:
    """One line for a browser call answered 4xx or 5xx. Nothing the user typed or attached:
    of the request only the action, Agent and operation key, of the answer only its error."""
    status, body, _ = answer
    if status < 400:
        return
    mode = call.values.get("mode") if call.action == "attachment" else None
    if status < 500 and (call.action in _POLLED_READS or mode == "read"):
        return
    try:
        reply = BrowserError.model_validate_json(body)
        error = reply.error or reply.code
    except ValueError:
        error = None
    key = call.values.get("operation_key")
    _log.warning(
        "User call refused: action=%s agent=%s operation_key=%s status=%d stage=%s cause=%s error=%s",
        call.action if mode is None else f"{call.action}/{mode}",
        call.agent,
        key if isinstance(key, str) else None,
        status,
        stage,
        cause,
        None if error is None else error[:_LOGGED_ERROR_CHARS],
    )


class ReadActivity(Protocol):
    async def __call__(
        self,
        agent: UUID,
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> LiveUserAgent | None: ...


class ReadActivities(Protocol):
    async def __call__(
        self,
        agents: Sequence[UUID],
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> tuple[LiveUserAgent, ...]: ...


_JSON_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_JSON_CONTENT = "application/json"


def _error_answer(status: int, message: str) -> JSONAnswer:
    return status, canonical_json({"error": message}), _JSON_CONTENT


def _nothing_nested(nested: dict[UUID, UUID]) -> bool:
    return not nested


class LocalRosterSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    node: LiveNodeID
    agents: tuple[LiveUserAgent, ...]
    parents: dict[UUID7, UUID7]
    """Birth parents."""
    nested: dict[UUID7, UUID7] = Field(
        default_factory=dict[UUID7, UUID7], exclude_if=_nothing_nested
    )
    """The parents the user set; absent from the wire while there are none."""
    parentless: tuple[UUID7, ...] = ()
    """The Agents `parents` was asked about that this Host has and no Agent created."""
    workers: tuple[WorkerObservation, ...]

    @model_validator(mode="after")
    def own_agents(self) -> Self:
        if any(
            row.node != self.node for row in (*self.agents, *(item.worker for item in self.workers))
        ):
            raise ValueError("Roster row belongs to another Host")
        if len({row.agent for row in self.agents}) != len(self.agents):
            raise ValueError("Roster contains duplicate Agents")
        return self

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


# The user actions whose effect the Agent list shows.
_SHOWN_IN_THE_LIST: frozenset[UserAction] = frozenset(
    {
        "set_chat_visibility",
        "advance_chat_seen",
        "clear_chat_unread",
        "mark_chat_unread",
        "answer_questions",
        "label",
        "nest",
    }
)


# A peer on the private network answers within 100 ms; a sleeping one never does. One round
# waits half the total, so a silent peer leaves time to ask the others for deeper descendants.
_PEER_LIVENESS_TIMEOUT_S = 2.0
_PEER_ROUND_TIMEOUT_S = 1.0

# (roots, Hosts not to ask, seconds) -> (the answers, the Hosts that did not give one)
type ReadRemoteSubtrees = Callable[
    [tuple[UUID, ...], frozenset[str], float],
    Awaitable[tuple[tuple[LocalRosterSnapshot, ...], tuple[str, ...]]],
]


class ReadRosterPass(Protocol):
    async def __call__(
        self,
        local_agents: Sequence[UUID],
        capabilities: LiveOperations,
        *,
        select_listed: Callable[
            [Mapping[UUID, AgentRecord], Mapping[UUID, WorkerIdentity]], tuple[UUID, ...]
        ],
        select_roots: Callable[
            [Mapping[UUID, UUID], Mapping[UUID, UUID], Sequence[UUID], Mapping[UUID, Hosted]],
            tuple[UUID, ...],
        ],
        is_focused: Callable[[UUID], bool] = ...,
        keep_hidden: frozenset[UUID] = ...,
    ) -> RosterPassData: ...


@dataclass(frozen=True, slots=True)
class HostLocalAPI:
    """Local application actions and snapshots for the browser and admitted Peer requests."""

    writes: HostLocalWrites
    apply: ApplyUser
    local_agents: Callable[[], Sequence[UUID]]
    activity: ReadActivity
    activities: ReadActivities
    records: Callable[[Sequence[UUID]], Awaitable[Mapping[UUID, AgentRecord]]]
    local_children: ReadWorkerObservations
    workers: Mapping[UUID, WorkerIdentity] = field(default_factory=dict[UUID, WorkerIdentity])
    alias_for: Callable[[UUID], int | None] = no_alias
    agent_rows: ReadAgentRows | None = None
    local_notifications: LocalNotificationSnapshot | None = None
    read_roster_pass: ReadRosterPass | None = None

    @property
    def node(self) -> str:
        return self.writes.node.local_node

    def _agents_here(self) -> tuple[UUID, ...]:
        # One held for a move is not active here and is still the user's to see and read.
        paused = self.writes.paused
        if not paused:
            return tuple(self.local_agents())
        return tuple(dict.fromkeys((*self.local_agents(), *tuple(paused))))

    def hosted_here(self, agent: UUID) -> bool:
        return agent in self._agents_here()

    async def not_started(self, agent: UUID) -> JSONAnswer | None:
        """The answer for an Agent this Host has as active and does not run; None for any other."""
        hosted = (await asyncio.to_thread(self.writes.read_hosted, (agent,))).get(agent)
        if hosted is None or not hosted.active:
            return None
        return _error_answer(503, str(self.writes.not_started(agent)))

    async def scoped(self, raw: bytes) -> JSONAnswer:
        request = parse_scoped_user(raw)
        if isinstance(request, tuple):
            return request
        if not self.hosted_here(request.agent):
            missing = await self.not_started(request.agent) or _error_answer(
                404, "agent is not hosted on any cluster node"
            )
            log_refused_call(request, "lookup", missing)
            return missing
        answer = await self.apply_here(request.action, request.agent, user_values(request))
        log_refused_call(request, "target", answer)
        return answer

    async def apply_here(self, action: UserAction, agent: UUID, raw: bytes) -> JSONAnswer:
        if not await asyncio.to_thread(self.writes.hosts, agent):
            return _error_answer(409, "user placement has changed")
        try:
            answer = await self.apply(action, agent, raw)
        except NotCurrentHostError:
            return _error_answer(409, "user placement has changed")
        return self._applied(answer) if action in _SHOWN_IN_THE_LIST else answer

    def _applied(self, answer: JSONAnswer) -> JSONAnswer:
        """The receipt of a write the Agent list shows, saying when the list has it."""
        status, body, content = answer
        if status != 200:
            return answer
        reply = _JSON_OBJECT.validate_json(body)
        # A refusal with status 200 names its `code` and wrote nothing.
        if "code" in reply:
            return answer
        reply["applied"] = AppliedAt(node=self.node, seq=self.writes.changes.seq).model_dump()
        return status, canonical_json(dict[str, object](reply)), content

    async def agent_liveness(
        self, agent: UUID, remote: ReadRemoteSubtrees | None = None
    ) -> ClusterLiveness:
        """Whether this Host's `agent` is busy, counting its descendants on every Host.

        Only the Agent and its descendants are read. Peers are asked only while the Agent is
        not yet known to be busy, all within one deadline, and a peer that did not answer is
        not asked again.
        """
        row = await self.activity(
            agent, live_operations(), include_schedules=True, include_workers=True
        )
        birth: dict[UUID, UUID] = {}
        nested: dict[UUID, UUID] = {}
        observed: list[WorkerObservation] = []
        unavailable: set[str] = set()
        seen = frontier = {agent}
        deadline: float | None = None
        # A Host answers for its whole local subtree; another round asks every Host for the
        # children of the Agents this round found.
        while True:
            roots = tuple(sorted(frontier))
            snapshots = [await self.local_subtree(roots)]
            birth.update(snapshots[0].parents)
            nested.update(snapshots[0].nested)
            observed.extend(snapshots[0].workers)
            derived = _solve_nested(agent, row, observed, birth, nested)
            if derived.active or remote is None:
                break
            now = asyncio.get_running_loop().time()
            deadline = now + _PEER_LIVENESS_TIMEOUT_S if deadline is None else deadline
            replies, lost = await remote(
                roots, frozenset(unavailable), min(_PEER_ROUND_TIMEOUT_S, deadline - now)
            )
            unavailable.update(lost)
            for snapshot in replies:
                birth.update(snapshot.parents)
                nested.update(snapshot.nested)
                observed.extend(snapshot.workers)
            snapshots.extend(replies)
            children = {child for one in snapshots for child in (*one.parents, *one.nested)}
            frontier = children - seen
            if not frontier:
                derived = _solve_nested(agent, row, observed, birth, nested)
                break
            seen = seen | frontier
        return ClusterLiveness(derived, tuple(sorted(unavailable)))

    async def local_subtree(self, roots: tuple[UUID, ...]) -> LocalRosterSnapshot:
        """The descendants of `roots` hosted here: their parent edges and activity.

        Both kinds of edge are followed; who takes the result decides which of them count.
        """
        birth, nested = await asyncio.to_thread(self._local_links)
        children: defaultdict[UUID, set[UUID]] = defaultdict(set)
        for child, parent in (*birth.items(), *nested.items()):
            children[parent].add(child)
        found: set[UUID] = set()
        pending = list(roots)
        while pending:
            for child in children.pop(pending.pop(), set[UUID]()):
                found.add(child)
                pending.append(child)
        async with asyncio.timeout(SNAPSHOT_TIMEOUT_S):
            workers = await self.local_children(*roots, include_visible=True) if found else ()
        return LocalRosterSnapshot(
            node=self.node,
            agents=(),
            workers=workers,
            parents={child: birth[child] for child in found if child in birth},
            nested={child: nested[child] for child in found if child in nested},
        )

    def _local_links(self) -> tuple[dict[UUID, UUID], dict[UUID, UUID]]:
        """This Host's birth and user-set edges.

        The registry, not just the running Agents: one that is deactivated or failed to start
        leaves the roster, yet its children still reach their nearest listed ancestor through it.
        """
        birth, nested = self.writes.read_links()
        for agent, identity in tuple(self.workers.items()):
            if identity.parent is not None:
                birth[agent] = identity.parent
        return birth, nested

    # meiva:note
    # A roster answer grows with what it shows, not with the registry: it carries the birth
    # edges above the Agents it mentions, and every nesting (the user writes those one by one).
    # A chain that leaves this Host is finished by the reader, which asks `local_births`.
    def read_node_schedules(self) -> str:
        """The Host's own schedules and every run of a schedule, as one value to compare."""
        node = self.writes.node
        with HOST_DB.read(node.host_db, timeout_s=node.timeout_s) as conn:
            return repr((read_schedules(conn), run_states(conn)))

    async def read_roster(
        self, *focuses: RosterFocus, keep_hidden: frozenset[UUID] = frozenset()
    ) -> tuple[LocalRosterSnapshot, Mapping[UUID, AgentRecord]]:
        """This Host's own rows, with what every local Agent's database said on the way;
        `focuses` are listed even if hidden, and `keep_hidden` keeps intermediate hidden ancestors
        linked by active cross-host descendants."""
        async with asyncio.timeout(SNAPSHOT_TIMEOUT_S):
            if self.read_roster_pass is not None:
                data = await self.read_roster_pass(
                    self._agents_here(),
                    live_operations(),
                    select_listed=lambda records, workers: self._listed_agents(
                        records, focuses, workers
                    ),
                    select_roots=_remote_roots,
                    is_focused=(
                        (
                            lambda agent: any(
                                focus.matches(agent, self.alias_for(agent)) for focus in focuses
                            )
                        )
                        if focuses
                        else not_focused
                    ),
                    keep_hidden=keep_hidden,
                )
                agents, workers = data.agents, data.workers
                birth, nested, records = data.birth, data.nested, data.records
                named = {*named_agents(agents, workers), *nested, *nested.values()}
                known = {
                    one: birth.get(one)
                    for one in lineage(named, birth)
                    if one in birth or one in data.hosted
                }
            else:
                records = await self.records(self._agents_here())
                agents = await self.activities(
                    self._listed_agents(records, focuses),
                    live_operations(),
                    include_schedules=True,
                    include_workers=True,
                )
                birth, nested = await asyncio.to_thread(self._local_links)
                linked = effective_parents(birth, nested)
                tops = set(linked.values()) - linked.keys() - {a.agent for a in agents}
                # Nothing is above a top this Host has, and it is not listed: no row anywhere
                # counts its hidden workers. Another Host's Agent may be listed there.
                here = await asyncio.to_thread(self.writes.read_hosted, tuple(tops))
                roots = tuple(sorted(tops - here.keys()))
                workers = await self.local_children(*roots) if roots else ()
                named = {*named_agents(agents, workers), *nested, *nested.values()}
                known = await asyncio.to_thread(self._births_above, named, birth)
        snapshot = LocalRosterSnapshot(
            node=self.node,
            agents=agents,
            workers=workers,
            parents={child: parent for child, parent in known.items() if parent is not None},
            nested=nested,
            parentless=tuple(sorted(child for child, parent in known.items() if parent is None)),
        )
        return snapshot, records

    async def local_births(self, agents: Set[UUID]) -> dict[UUID, UUID | None]:
        """Who created `agents` and the Agents above them, as far as this Host knows."""

        def read() -> dict[UUID, UUID | None]:
            return self._births_above(agents, self._local_links()[0])

        return await asyncio.to_thread(read)

    def _births_above(
        self, agents: Set[UUID], birth: Mapping[UUID, UUID]
    ) -> dict[UUID, UUID | None]:
        found = lineage(agents, birth)
        here = self.writes.read_hosted(tuple(found - birth.keys()))
        return {one: birth.get(one) for one in found if one in birth or one in here}

    # meiva:note
    # The roster's own rows: every local Agent except hidden workers, which reach the roster as
    # their parent's worker observations instead. A host carries thousands of finished hidden
    # workers, so only the listed ones get a row. The user's focus is listed even if hidden.
    def _listed_agents(
        self,
        records: Mapping[UUID, AgentRecord],
        focuses: Sequence[RosterFocus],
        workers: Mapping[UUID, WorkerIdentity] | None = None,
    ) -> tuple[UUID, ...]:
        worker_map = self.workers if workers is None else workers

        def listed(agent: UUID, *, choice: bool | None) -> bool:
            identity = worker_map.get(agent)
            born = identity is None or identity.born_displayed
            if on_user_roster(born_displayed=born, choice=choice):
                return True
            return any(focus.matches(agent, self.alias_for(agent)) for focus in focuses)

        return tuple(
            agent for agent, record in records.items() if listed(agent, choice=record.choice)
        )


def _remote_roots(
    birth: Mapping[UUID, UUID],
    nested: Mapping[UUID, UUID],
    listed_agents: Sequence[UUID],
    hosted: Mapping[UUID, Hosted],
) -> tuple[UUID, ...]:
    linked = effective_parents(birth, nested)
    tops = set(linked.values()) - linked.keys() - set(listed_agents)
    # Nothing is above a top this Host has, and it is not listed: no row anywhere
    # counts its hidden workers. Another Host's Agent may be listed there.
    return tuple(sorted(tops - hosted.keys()))


def _solve_nested(
    agent: UUID,
    row: LiveUserAgent | None,
    observed: Sequence[WorkerObservation],
    birth: Mapping[UUID, UUID],
    nested: Mapping[UUID, UUID],
) -> DerivedLiveness:
    parents = effective_parents(birth, nested)
    return solve_agent(agent, row, nest_observations(tuple(observed), parents, nested), parents)


@dataclass(slots=True)
class AgentLivenessLink:
    """`agent_liveness` of the Host API, which is built after the capabilities that call it."""

    read: Callable[[UUID], Awaitable[ClusterLiveness]] | None = None

    async def __call__(self, agent: UUID) -> ClusterLiveness:
        if self.read is None:
            raise RuntimeError("Agent liveness is read before the Host API exists")
        return await self.read(agent)


def parse_scoped_user(raw: bytes) -> ScopedUserCall | JSONAnswer:
    try:
        call = ScopedUserCall.model_validate_json(raw)
    except ValueError:
        return _error_answer(400, "invalid user request")
    if call.values.get("agent") != str(call.agent):
        return _error_answer(400, "user request targets a different Agent")
    return call


def user_values(call: ScopedUserCall) -> bytes:
    return canonical_json(dict[str, object](call.values))


def roster_focus(raw: bytes) -> RosterFocus | None:
    """`{}`, or `{"focus": "<alias>"}` / `{"focus": "<agent UUID>"}` for the Agent being opened."""
    parameters = _JSON_OBJECT.validate_json(raw)
    if parameters == {}:
        return None
    match parameters:
        case {"focus": str() as value} if len(parameters) == 1:
            if value.isascii() and value.isdigit():
                return RosterFocus(alias=value)
            return RosterFocus(agent=parse_agent_uuid(value))
        case _:
            raise ValueError("user live roster takes only a focus")


def roster_rows(
    focus: RosterFocus | None,
    snapshots: tuple[LocalRosterSnapshot, ...],
    births: Mapping[UUID, UUID | None] | None = None,
) -> list[dict[str, object]]:
    """The visible list of what the Hosts said. `births` adds what was asked for beyond the
    snapshots' own edges."""
    birth = {child: parent for child, parent in (births or {}).items() if parent is not None}
    nested: dict[UUID, UUID] = {}
    for snapshot in snapshots:
        birth.update(snapshot.parents)
        nested.update(snapshot.nested)
    parents = effective_parents(birth, nested)
    current: dict[UUID, LiveUserAgent] = {
        row.agent: row
        for row in one_per_key(
            (row for snapshot in snapshots for row in snapshot.agents),
            key=lambda row: row.agent,
            content=lambda row: row.model_dump_json(),
            what="Agent",
            # Until a move is finished, the Host the Agent is leaving is the one that can.
            freshness=lambda row: "" if row.moving_to is None else "moving",
        )
    }
    workers = tuple(
        item
        for snapshot in snapshots
        for item in snapshot.workers
        # Of an Agent two Hosts claim, only the workers of the row that is shown.
        if item.worker.agent is None
        or (shown := current.get(item.worker.agent)) is None
        or shown.node == snapshot.node
    )
    return visible_roster(
        nest_rows(dict(sorted(current.items())), parents, nested),
        nest_observations(workers, parents, nested),
        focus=focus,
        parent_links=parents,
    )


def build_local_api(
    writes: HostLocalWrites,
    local_agents: Callable[[], Sequence[UUID]],
    apply: ApplyUser,
    activity: UserActivity,
    *,
    agent_rows: ReadAgentRows,
    local_notifications: LocalNotificationSnapshot,
) -> HostLocalAPI:
    return HostLocalAPI(
        writes,
        apply,
        local_agents,
        activity.read,
        activity.read_many,
        activity.records_of,
        activity.children,
        workers=activity.workers,
        alias_for=activity.alias_for,
        agent_rows=agent_rows,
        local_notifications=local_notifications,
        read_roster_pass=activity.read_roster_pass,
    )
