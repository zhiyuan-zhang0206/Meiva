import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from base.api_contracts.conversation.chat.live_chat import LiveHostModel
from base.api_contracts.conversation.inbox.inbox_delivery import delivery_argument
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.inbox.quote import host_chat_payload
from base.api_contracts.conversation.timeline.timeline_v4 import (
    RunStateFrame,
    TimelineItemV4,
    TimelinePageV4,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.agents.agent_roster import (
    RosterAgent,
    RosterPendingRuntime,
    read_roster_rows,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import ReadSelfTimeline
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.identity import parse_agent_uuid
from base.daemon.health import RouteHandler
from mmhr.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from mmhr.agent_host.invocation.external.host_commands import (
    HostCommands,
    wrap_scoped_commands,
)
from mmhr.agent_host.invocation.external.host_projection_reads import ProjectionReader
from mmhr.agent_host.invocation.host_local import (
    ClientOwnedError,
    HostLocalWrites,
    RosterCache,
    SenderLookup,
    is_compact_composer_command,
    require_host_runner,
)
from mmhr.agent_host.invocation.host_runtime.user_views.agent_label import (
    RosterFacts,
    birth_displays,
    no_agent,
    no_alias,
    roster_facts,
)
from mmhr.agent_host.invocation.host_runtime.user_views.chat_view import (
    ChatViewSubmission,
    write_chat_view,
)
from mmhr.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from mmhr.agent_host.invocation.host_runtime.user_views.user_activity import (
    WorkerIdentity,
    worker_identity,
)
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.settlement.open_turn import (
    SeenTurnStarts,
    read_open_turn,
)
from mmhr.browser_http.contracts.attention import AttentionFocusIn
from mmhr.browser_http.contracts.receipts import (
    CancelTurnReceipt,
    ChatViewReceipt,
    CompactQueuedReceipt,
)
from mmhr.browser_http.contracts.session import BrowserError
from mmhr.browser_http.contracts.user_capability import UserAction
from mmhr.domain.inbox.host_write import (
    AgentMovingError,
    DeliveryResult,
    EmptyMessageError,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from mmhr.domain.timeline.v4_store import TimelineStoreV4
from mmhr.domain.to_user.host_links import LinkedFilePolicy
from mmhr.domain.to_user.markdown_images import (
    MarkdownImageCache,
    enrich_page_markdown_images,
)
from mmhr.domain.upload_delivery.host_attachments import AttachmentConflictError

from .capabilities.bindings import OPERATIONS
from .capabilities.callers import UserCaller
from .capabilities.user.capability import (
    LocalRoster,
    UserAccess,
    UserLabels,
    UserOperations,
    invoke_user,
    user_endpoint,
    user_payload,
    user_request_agent,
)
from .capabilities.user.contracts import (
    RUNTIME_CONFIGURE_PATH,
    AgentSend,
    UserCancelTurn,
    UserConfigure,
    UserEmpty,
    UserFork,
    UserSubmit,
    UserTimelinePage,
    send_receipt,
    user_json,
    user_receipt,
)
from .capabilities.user.table import USER_SCOPED_PATH, UserBinding
from .config import AgentConfig
from .interactions.auto_label.service import AutoLabelService
from .interactions.fork import fork_error_status
from .interactions.questions import HostQuestions
from .interactions.quote_admission import valid_host_quote
from .interactions.steps import HostSteps
from .interactions.usage_ledger import ActivityReader
from .interactions.user_routing.agent_ref import with_agent_refs
from .interactions.user_routing.route_actions import (
    UserDelivery,
    UserRouteActions,
)
from .notifications.snapshot import HostNotifications
from .registry.host_registry import HostRegistry

_log = logging.getLogger(__name__)
_json, _receipt = user_json, user_receipt


type JSONAnswer = tuple[int, bytes, str]
type RouteMap = dict[tuple[str, str], RouteHandler]


class LiveUserRoutes(Protocol):
    async def scoped(self, raw: bytes) -> JSONAnswer: ...


class RoutedUserRoutes(LiveUserRoutes, Protocol):
    async def forward(self, action: UserAction, agent: UUID, raw: bytes) -> JSONAnswer | None: ...

    async def peer_agent_rows(self) -> tuple[dict[str, tuple[RosterAgent, ...]], set[str]]: ...


type UserForward = Callable[[UserAction, UUID, bytes], Awaitable[JSONAnswer | None]]


_ERROR_RESPONSES: tuple[tuple[type[Exception], int, BrowserError], ...] = (
    (ValidationError, 400, BrowserError(error="invalid request payload")),
    (PrincipalNotAuthorizedError, 404, BrowserError(error="agent is not registered on this host")),
    (
        ClientOwnedError,
        409,
        BrowserError(error="the current session is owned by the attached client"),
    ),
    (NotCurrentHostError, 503, BrowserError(error="local host is unavailable")),
    (
        AttachmentConflictError,
        409,
        BrowserError(error="attachment operation identifies different content"),
    ),
    (
        OperationKeyConflictError,
        409,
        BrowserError(error="operation key identifies another message"),
    ),
    (EmptyMessageError, 422, BrowserError(error=str(EmptyMessageError()))),
    (ValueError, 400, BrowserError(error="invalid request values")),
)


def _errors(route: Callable[[bytes], Awaitable[JSONAnswer]]) -> RouteHandler:
    async def handle(body: bytes) -> JSONAnswer:
        try:
            return await route(body)
        except AgentMovingError as exc:
            # Unlike the other refusals, this one says what the user can do.
            return _json(503, BrowserError(error=str(exc)).wire())
        except Exception as exc:
            if (fork_status := fork_error_status(exc)) is not None:
                return _json(fork_status, BrowserError(error=str(exc)).wire())
            for exc_type, status, payload in _ERROR_RESPONSES:
                if isinstance(exc, exc_type):
                    return _json(status, payload.wire())
            raise

    return handle


@dataclass(frozen=True, slots=True)
class LocalRoutes(UserRouteActions):
    writes: HostLocalWrites
    delivery: UserDelivery
    agents: Mapping[UUID, Harness]
    local_principal: OriginPrincipal
    alias_for: Callable[[UUID], int | None] = no_alias
    # The Agent this Host knows a number to name; it asks no other Host, as `lookup_alias` does.
    numbered_agent: Callable[[int], UUID | None] = no_agent
    lookup_alias: Callable[[int], Awaitable[UUID | None]] | None = None
    # An Agent the user shows may need an alias.
    alias_wanted: Callable[[], None] | None = None
    watch: ConversationStreams | None = None
    workspaces: Mapping[UUID, Path] = field(default_factory=dict[UUID, Path])
    linked_files: LinkedFilePolicy | None = None
    image_cache: MarkdownImageCache = field(default_factory=MarkdownImageCache)
    questions: HostQuestions | None = None
    steps: HostSteps | None = None
    models: Mapping[UUID, LiveHostModel] = field(default_factory=dict[UUID, LiveHostModel])
    waiting: Mapping[UUID, RosterPendingRuntime] = field(
        default_factory=dict[UUID, RosterPendingRuntime]
    )
    sender_lookup: SenderLookup | None = None
    usage_activity: ActivityReader | None = None
    on_user_send: Callable[[UUID], None] | None = None
    commands: HostCommands | None = None
    labels: UserLabels = field(default_factory=UserLabels)
    nest: Callable[[UUID, UUID | None], Awaitable[None]] | None = None
    fork: Callable[[UserFork], Awaitable[JSONAnswer]] | None = None
    birth_displays: Callable[[UUID], bool] = field(default_factory=lambda: birth_displays({}))
    runtime: RouteHandler | None = None
    read_attached_in_conn: Callable[[UUID, Connection, Runner], AttachedRunStatus | None] | None = (
        None
    )
    projection: ProjectionReader | None = None
    user_access: UserAccess = field(default_factory=UserAccess)
    attention_focus: Callable[[AttentionFocusIn], Awaitable[JSONAnswer]] | None = None
    notifications: HostNotifications | None = None
    auto_label: AutoLabelService | None = None
    _roster: RosterCache[tuple[UUID, RosterFacts]] = field(default_factory=RosterCache, init=False)
    _turn_starts: SeenTurnStarts = field(default_factory=SeenTurnStarts, init=False)

    def __post_init__(self) -> None:
        access = self.user_access
        access.writes = self.writes
        access.require_agent = self.require_agent
        access.labels = self.labels
        access.nest = self.nest
        access.fork = self.fork
        access.roster = self.read_roster
        access.timeline = self._user_timeline
        access.send_message = self._user_send_message
        access.activity = self._user_activity
        access.questions = self._user_questions
        access.steps = self._user_steps
        access.commands = self._user_slash_commands
        access.files = self._user_files
        access.write_view = self._user_write_view
        access.local_send = self._user_local_send
        access.attention_focus = (
            self._call_attention_focus if self.attention_focus is not None else None
        )

    @property
    def projection_reader(self) -> ProjectionReader:
        if self.projection is None:
            raise RuntimeError("Host timeline routes require the Host projection reader")
        return self.projection

    def build(
        self,
        delivery: AgentMessageDelivery | None,
        *,
        relay: RoutedUserRoutes | None = None,
    ) -> RouteMap:
        user = None if relay is None else relay.forward
        self.bind_user_routes(delivery, relay)
        access = self.user_access
        endpoint = user_endpoint(access)
        routes: RouteMap = {}
        for operation in OPERATIONS:
            binding = operation.user
            if binding is None or binding.local_path is None:
                continue
            if binding.requires == "delivery" and delivery is None:
                continue
            if binding.placement == "routed":
                handler = self._routed(binding, endpoint, user)
            else:
                handler = self._local_user_route(endpoint, binding)
            routes["POST", f"/host-local{binding.local_path}"] = _errors(handler)
        routes["POST", "/host-local/cancel"] = _errors(
            self._routed_action("cancel", UserCancelTurn, self.cancel_turn, user)
        )
        routes["POST", RUNTIME_CONFIGURE_PATH] = _errors(
            self._routed_action("configure", UserConfigure, self._turn_repair("configure"), user)
        )
        routes["POST", "/host-local/notifications"] = _errors(self.read_notifications)
        return routes

    def bind_user_routes(
        self,
        delivery: AgentMessageDelivery | None,
        relay: RoutedUserRoutes | None,
    ) -> None:
        access = self.user_access
        access.peer_roster = None if relay is None else relay.peer_agent_rows
        if delivery is None:
            access.local_send = None
        else:

            async def local_send(request: AgentSend) -> JSONAnswer:
                return await self._send_message(request, delivery)

            access.local_send = local_send

    def _local_user_route(self, endpoint: UserOperations, binding: UserBinding) -> RouteHandler:
        caller = UserCaller(self.writes.node.local_node)

        async def route(body: bytes) -> JSONAnswer:
            if binding.local_request is not None:
                _ = binding.local_request.model_validate_json(body)
            return await invoke_user(
                endpoint,
                caller,
                binding.action or binding.local_path,
                binding.request,
                binding.call,
                body,
            )

        return route

    def _routed(
        self,
        binding: UserBinding,
        endpoint: UserOperations,
        user: UserForward | None,
    ) -> RouteHandler:
        local = self._local_user_route(endpoint, binding)
        action = binding.action
        if user is None or action is None:
            return local
        request_model = binding.local_request or binding.request

        async def call(body: bytes) -> JSONAnswer:
            request = request_model.model_validate_json(body)
            target = user_request_agent(request)
            if target is not None:
                result = await user(action, target, user_payload(request))
                if result is not None:
                    if action == "commands" and result[0] == 503 and self.commands is not None:
                        return await asyncio.to_thread(
                            self.commands.agent_response, harness=self.agents.get(target)
                        )
                    return result
            elif action != "commands":
                raise ValueError(f"user {action} names no Agent")
            return await local(body)

        return call

    def _routed_action(
        self,
        action: UserAction,
        model: type[UserCancelTurn | UserConfigure],
        local: RouteHandler,
        user: UserForward | None,
    ) -> RouteHandler:
        if user is None:
            return local

        async def call(body: bytes) -> JSONAnswer:
            request = model.model_validate_json(body)
            target = parse_agent_uuid(request.agent)
            result = await user(
                action, target, request.model_dump_json(exclude_unset=True).encode()
            )
            if result is None:
                return await local(body)
            return result

        return call

    def _turn_repair(self, action: UserAction | str) -> RouteHandler:
        if action == "configure":
            return self.runtime or _no_runtime
        raise ValueError(f"unsupported user action: {action}")

    async def refuse_scoped_user(self, _body: bytes) -> JSONAnswer:
        return _json(404, {"error": "user relay is not configured on this Node"})

    def scoped_handler(self, relay: LiveUserRoutes | None) -> RouteHandler:
        base = _errors(self.refuse_scoped_user if relay is None else relay.scoped)
        return wrap_scoped_commands(self.commands, self.agents, base)

    async def apply_user(self, action: UserAction, agent: UUID, body: bytes) -> JSONAnswer:
        bindings = OPERATIONS.user_bindings()
        if action in bindings:
            _, binding = bindings[action]
            endpoint = user_endpoint(self.user_access)
            caller = UserCaller(self.writes.node.local_node)

            async def call(raw: bytes) -> JSONAnswer:
                return await invoke_user(
                    endpoint,
                    caller,
                    action,
                    binding.request,
                    binding.call,
                    raw,
                    expected_agent=agent,
                )

            return await _errors(call)(body)

        if action == "cancel":

            async def cancel(raw: bytes) -> JSONAnswer:
                query = UserCancelTurn.model_validate_json(raw)
                if query.agent != agent:
                    raise ValueError("user cancellation targets a different Agent")
                return await self._commit_cancel(query)

            return await _errors(cancel)(body)

        if action == "configure":
            return await _errors(self._turn_repair(action))(body)
        raise ValueError(f"unsupported user action: {action}")

    def _write_chat_view(self, request: ChatViewSubmission) -> JSONAnswer:
        agent = self.require_agent(request.agent)
        born = self.birth_displays(agent)
        with self.writes.local_turn_transaction(agent, write=True) as (
            conn,
            _,
        ):
            view = write_chat_view(conn, request.command, born_displayed=born)
        if not view.hidden and self.alias_wanted is not None:
            self.alias_wanted()
        return _json(
            200,
            ChatViewReceipt(agent=agent, chat_view=view).model_dump(mode="json"),
        )

    def require_agent(self, raw: UUID) -> UUID:
        agent = parse_agent_uuid(raw)
        if agent not in self.agents:
            raise PrincipalNotAuthorizedError(str(agent))
        return agent

    async def submit(self, body: bytes) -> JSONAnswer:
        return await self._commit_message(UserSubmit.model_validate_json(body))

    async def _commit_message(self, message: UserSubmit) -> JSONAnswer:
        agent = self.require_agent(message.agent)
        operation_key = OperationKey(message.operation_key)
        delivery = message.delivery
        if message.quote is None and is_compact_composer_command(message.content):

            def check() -> None:
                with self.writes.local_turn_transaction(agent, write=False) as (_conn, hosted):
                    require_host_runner(hosted)

            await asyncio.to_thread(check)
            await self.delivery.queue_compact(agent, operation_key.value)
            receipt = CompactQueuedReceipt(
                kind="compact_queued", agent=agent, operation_key=operation_key.value
            )
            return _json(202, receipt.model_dump(mode="json"))
        if (quote := message.quote) is not None:
            prior = InboundRequest(
                agent,
                self.local_principal,
                operation_key,
                InboxKind.USER,
                message.content,
                host_chat_payload(message.quote),
                **delivery_argument(delivery),
            )
            receipt = await asyncio.to_thread(self.writes.peer_inbound_receipt, prior, commit=False)
            if receipt is not None:
                return _json(
                    200, send_receipt(receipt.receipt, inserted=False).model_dump(mode="json")
                )
            if not await valid_host_quote(self.writes, self.local_principal, agent, quote):
                return _json(
                    409, {"code": "quote_unavailable", "error": "The quoted message is unavailable"}
                )

        def commit() -> tuple[DeliveryResult, TimelineItemV4 | None, str | None]:
            request = InboundRequest(
                agent,
                self.local_principal,
                operation_key,
                InboxKind.USER,
                message.content,
                host_chat_payload(message.quote),
                **delivery_argument(delivery),
            )
            result = self.writes.accept(request)
            item: TimelineItemV4 | None = None
            label_prompt: str | None = None
            if result.inserted and (
                self.watch is not None
                or (
                    self.auto_label is not None
                    and self.auto_label.is_candidate(agent, message.content)
                )
            ):
                with self.writes.local_turn_transaction(agent, write=False) as (
                    conn,
                    _,
                ):
                    if self.watch is not None:
                        item = TimelineStoreV4().get_item_by_inbox_id(conn, result.receipt.inbox_id)
                    if self.auto_label is not None:
                        label_prompt = self.auto_label.check_in_conn(agent, conn, message.content)
            return result, item, label_prompt

        result, item, label_prompt = await asyncio.to_thread(commit)
        if result.inserted:
            if self.watch is not None and item is not None:
                if item.turn_id is None:
                    self.watch.publish_upsert(agent, item)
                else:
                    # A fast turn may have settled before the send read its row. Publish that
                    # row with the rest of the record instead of overtaking its replay.
                    self.watch.changed(agent)
            if self.on_user_send is not None:
                await asyncio.to_thread(self.on_user_send, agent)
            if self.auto_label is not None and label_prompt is not None:
                _ = self.auto_label.schedule(agent, label_prompt)
        return _json(
            200, send_receipt(result.receipt, inserted=result.inserted).model_dump(mode="json")
        )

    def _timeline_changed(self, agent: UUID) -> None:
        if self.watch is not None:
            self.watch.changed(agent)

    def read_run(self, agent: UUID, conn: Connection, runner: Runner) -> RunStateFrame:
        """Whether the Agent runs: the one answer the timeline page and its stream both give."""
        turn_id = self.delivery.running_turn_id(agent)
        attached = (
            None
            if turn_id is not None or self.read_attached_in_conn is None
            else self.read_attached_in_conn(agent, conn, runner)
        )
        status = "running" if turn_id is not None else attached or "idle"
        # Both the managed lane and a Bridge replay record the turn in progress and its start.
        turn = read_open_turn(conn) if status == "running" else None
        started = None if turn is None else turn.started_at
        if turn_id is None:
            started = self._turn_starts.start(
                agent, running=status == "running", recorded=started, now=self._now_iso
            )
        return RunStateFrame(
            active_turn_id=turn_id,
            run_status=status,
            turn_started_at=started,
            active_turn_inbox_ids=None
            if turn is None or turn_id is None
            else turn.inbox_ids or None,
        )

    def _now_iso(self) -> str:
        return self.projection_reader.now().astimezone(UTC).isoformat()

    async def cancel_turn(self, body: bytes) -> JSONAnswer:
        return await self._commit_cancel(UserCancelTurn.model_validate_json(body))

    async def _commit_cancel(self, query: UserCancelTurn) -> JSONAnswer:
        agent = self.require_agent(query.agent)
        canceled = await self.delivery.request_cancel(agent, turn_id=query.turn_id)
        return _json(
            200,
            CancelTurnReceipt(
                agent=agent, turn_id=query.turn_id, cancel_requested=canceled
            ).model_dump(mode="json"),
        )

    async def read_roster(self) -> LocalRoster:
        return await asyncio.to_thread(self._roster_of, self.agents)

    def _roster_of(self, harnesses: Mapping[UUID, Harness]) -> LocalRoster:
        agents: list[dict[str, object]] = []
        for agent, facts in self.writes.read_roster_snapshots(
            sorted(harnesses),
            roster_facts(self.labels.birth, self.birth_displays),
            cache=self._roster,
        ):
            model, waiting = self.models.get(agent), self.waiting.get(agent)
            agents.append(
                {
                    "agent": agent,
                    "harness": harnesses[agent].value,
                    "node": self.writes.node.local_node,
                    "has_workspace": agent in self.workspaces,
                    "display_to_user": facts.shown,
                    "alias": self.alias_for(agent),
                    "label": facts.label,
                    "last_active_at": None
                    if facts.last_active_at is None
                    else facts.last_active_at.isoformat(),
                    **({"host_model": model.model_dump()} if model else {}),
                    **({"pending_runtime": waiting.model_dump(mode="json")} if waiting else {}),
                }
            )
        return [(row, agents[index]) for index, row in read_roster_rows(agents, _log.warning)]

    async def read_agent_rows(self, target: UUID | int | None = None) -> tuple[RosterAgent, ...]:
        """The Agents this Host started; for a `target`, that Agent when the registry has it as
        active, started or not, so that a caller finds the Host that can say why it is not."""
        if target is None:
            return tuple(row for row, _ in await self.read_roster())
        agent = self.numbered_agent(target) if isinstance(target, int) else target
        if agent is None:
            return ()

        def named() -> LocalRoster:
            hosted = self.writes.read_hosted((agent,)).get(agent)
            if hosted is None or not hosted.active:
                return []
            return self._roster_of({agent: self.agents.get(agent, hosted.harness)})

        return tuple(row for row, _ in await asyncio.to_thread(named))

    async def read_notifications(self, body: bytes) -> JSONAnswer:
        _ = UserEmpty.model_validate_json(body)
        notifications = self.notifications
        if notifications is None:
            return _json(503, {"error": "notification snapshots are unavailable"})
        try:
            snapshot = await notifications.snapshot()
        except (OSError, SQLiteError, ValueError, NotCurrentHostError):
            return _json(503, {"error": "notification snapshots are unavailable"})
        return 200, snapshot.model_dump_json().encode(), "application/json"

    async def agent_by_alias(self, alias: int) -> UUID | None:
        return None if self.lookup_alias is None else await self.lookup_alias(alias)

    async def read_timeline(self, body: bytes) -> JSONAnswer:
        return await self._query_timeline(UserTimelinePage.model_validate_json(body))

    async def read_self_timeline(self, agent: UUID, request: ReadSelfTimeline) -> TimelinePageV4:
        query = UserTimelinePage(
            agent=agent,
            before_seq=request.before_seq,
            after_seq=request.after_seq,
            limit=request.limit,
        )
        status, response, _ = await self._query_timeline(query)
        if status != 200:
            raise ValueError("Timeline page is unavailable")
        return TimelinePageV4.model_validate_json(response)

    async def _query_timeline(self, query: UserTimelinePage) -> JSONAnswer:
        agent = self.require_agent(query.agent)
        store = TimelineStoreV4()
        before_seq = None if query.before_seq is None else int(query.before_seq)
        after_seq = None if query.after_seq is None else int(query.after_seq)
        server_now = self.projection_reader.now().astimezone(UTC).isoformat()

        def read_page() -> TimelinePageV4:
            with self.writes.local_turn_transaction(agent, write=False) as (conn, hosted):
                page = store.read_page(
                    conn, before_seq=before_seq, after_seq=after_seq, limit=query.limit
                )
                run = self.read_run(agent, conn, hosted.runner)
            wire = page.to_wire(run=run, server_now=server_now)
            return enrich_page_markdown_images(
                wire,
                workspace=self.workspaces.get(agent),
                policy=self.linked_files,
                cache=self.image_cache,
            )

        wire = await asyncio.to_thread(read_page)
        return 200, wire.model_dump_json().encode(), "application/json"

    async def _send_message(self, message: AgentSend, delivery: AgentMessageDelivery) -> JSONAnswer:
        source = self.require_agent(message.source)
        target = parse_agent_uuid(message.agent)
        key = OperationKey(message.operation_key)
        receipt = await delivery.send(source, target, key, message.content, kind=InboxKind.PEER)
        return _json(
            200,
            {
                "source": str(source),
                "agent": str(target),
                "operation_key": key.value,
                "receipt": _receipt(receipt).model_dump(mode="json"),
            },
        )


def local_user_routes(
    routes: LocalRoutes,
    delivery: AgentMessageDelivery | None,
    relay: RoutedUserRoutes | None,
    *,
    local: LiveUserRoutes | None = None,
) -> RouteMap:
    built = routes.build(delivery, relay=relay)
    scoped = {("POST", USER_SCOPED_PATH): routes.scoped_handler(local if relay is None else relay)}
    return with_agent_refs({**built, **scoped}, routes.agent_by_alias)


async def _no_runtime(_raw: bytes) -> JSONAnswer:
    return _json(404, {"error": "runtime overrides need an external harness host"})


def user_worker_identities(
    registry: HostRegistry,
    roster: Mapping[UUID, Harness],
    running_model: Callable[[AgentConfig], str | None],
) -> Mapping[UUID, WorkerIdentity]:
    """Of the Agents in `roster`, those below another one."""
    return registry.view(
        lambda entry: (
            worker_identity(entry, running_model(entry)) if entry.agent in roster else None
        )
    )
