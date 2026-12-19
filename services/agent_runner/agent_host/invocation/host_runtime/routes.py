import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from functools import partial
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from base.agents.history.live_cursor import TimelineCursor
from base.agents.history.live_timeline import LiveTimelinePage
from base.agents.inbox.host_write import (
    DeliveryResult,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.host_sdk import ReadSelfTimeline
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.incarnation.prior_messages import (
    PriorChatCursorStaleError,
    PriorChatPageUnavailableError,
)
from base.agents.messages.quote import host_chat_payload
from base.agents.to_user.host_links import LinkedFilePolicy
from base.agents.upload_delivery.host_attachments import AttachmentConflictError
from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_roster import RosterAgent, read_roster_rows
from base.api_contracts.inbox_delivery import InboxDelivery, delivery_argument
from base.api_contracts.live_chat import TimelineHead
from base.api_contracts.web.attention import AttentionFocusIn
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.daemon.health import RouteHandler
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.external.host_commands import (
    HostCommands,
    wrap_scoped_commands,
)
from services.agent_runner.agent_host.invocation.external.host_compact import (
    is_compact_composer_command,
)
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    ClientOwnedError,
    HostLocalWrites,
    HostScopeCheck,
    RosterCache,
)
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
)

from .capabilities.bindings import OPERATIONS
from .capabilities.callers import OperatorCaller
from .capabilities.operator.capability import (
    LocalRoster,
    OperatorAccess,
    OperatorLabels,
    OperatorOperations,
    invoke_operator,
    operator_endpoint,
    operator_payload,
    operator_request_agent,
)
from .capabilities.operator.contracts import (
    RUNTIME_CONFIGURE_PATH,
    AgentSend,
    OperatorCancelTurn,
    OperatorConfigure,
    OperatorLiveRosterQuery,
    OperatorReadTurn,
    OperatorReconcileTurn,
    OperatorScopedWatch,
    OperatorSettleTurn,
    OperatorSubmit,
    OperatorTimelinePage,
    operator_json,
    operator_receipt,
    send_receipt,
)
from .capabilities.operator.table import OPERATOR_SCOPED_PATH, OperatorBinding
from .config import HostConfig, ManagedBirthFacts
from .history import HistoryUnavailableError
from .interactions.mcp_ops.attached_chat import (
    AttachedCursorStaleError,
    ReadRunStatus,
    attached_chat_page,
)
from .interactions.operator_routing.agent_ref import with_agent_refs
from .interactions.operator_routing.current_placement import CurrentPlacement
from .interactions.operator_routing.route_actions import OperatorRouteActions
from .interactions.operator_routing.settle_route import reconcile_route, settle_route
from .interactions.prior_timeline import (
    prior_timeline_fields,
    prior_window_page,
    verify_prior_request,
)
from .interactions.questions import HostQuestions
from .interactions.quote_admission import valid_host_quote
from .interactions.steps import HostSteps
from .interactions.timeline_turn import (
    SenderLookup,
    TimelineRequestPlan,
    plan_timeline_request,
    read_timeline_candidates,
    render_read_turn,
    render_timeline_entries,
)
from .interactions.usage_ledger import ActivityReader
from .peer.agent_label import LabelledAgent, birth_displays, labelled_agent
from .peer.chat_view import ChatViewSubmission, write_chat_view
from .peer.live_chat import LiveChatWatch
from .peer.operator_activity import WorkerIdentity, directory_worker, managed_worker
from .peer.operator_relay import (
    OperatorRelay,
    UserSendObserver,
    notify_inserted_user_send,
    wrap_scoped_send_observer,
)
from .peer.operator_wire import LiveHostModel, OperatorAction

_log = logging.getLogger(__name__)
_json, _receipt = operator_json, operator_receipt


type JSONAnswer = tuple[int, bytes, str]
type RouteMap = dict[tuple[str, str], RouteHandler]
type OperatorForward = Callable[[OperatorAction, UUID, bytes], Awaitable[JSONAnswer | None]]


_ERROR_RESPONSES: tuple[tuple[type[Exception], int, dict[str, object]], ...] = (
    (ValidationError, 400, {"error": "invalid request payload"}),
    (PrincipalNotAuthorizedError, 404, {"error": "agent is not registered on this host"}),
    (ClientOwnedError, 409, {"error": "the current session is owned by the attached client"}),
    (NotCurrentHostError, 503, {"error": "local host is unavailable"}),
    (
        PriorChatCursorStaleError,
        409,
        {"code": "prior_cursor_stale", "error": "prior message cursor is stale"},
    ),
    (PriorChatPageUnavailableError, 503, {"error": "prior message page is unavailable"}),
    (HistoryUnavailableError, 503, {"error": "agent history is unavailable"}),
    (HostTurnNotFoundError, 404, {"error": "turn has not been claimed"}),
    (AttachmentConflictError, 409, {"error": "attachment operation identifies different content"}),
    (OperationKeyConflictError, 409, {"error": "operation key identifies another message"}),
    (ValueError, 400, {"error": "invalid request values"}),
)


def _errors(route: Callable[[bytes], Awaitable[JSONAnswer]]) -> RouteHandler:
    async def handle(body: bytes) -> JSONAnswer:
        try:
            return await route(body)
        except Exception as exc:
            for exc_type, status, payload in _ERROR_RESPONSES:
                if isinstance(exc, exc_type):
                    return _json(status, payload)
            raise

    return handle


@dataclass(frozen=True, slots=True)
class LocalRoutes(OperatorRouteActions):
    writes: HostLocalWrites
    turns: HostTurnExecutor
    agents: Mapping[UUID, Harness]
    local_principal: OriginPrincipal
    inactive_agents: frozenset[UUID] = frozenset()
    aliases: LegacyAgentAliases | None = None
    managed_births: Mapping[UUID, ManagedBirthFacts] = field(
        default_factory=dict[UUID, ManagedBirthFacts]
    )
    lookup_number: Callable[[int], UUID | None] | None = None
    watch: LiveChatWatch | None = None
    workspaces: Mapping[UUID, Path] = field(default_factory=dict[UUID, Path])
    linked_files: LinkedFilePolicy | None = None
    questions: HostQuestions | None = None
    steps: HostSteps | None = None
    models: Mapping[UUID, LiveHostModel] = field(default_factory=dict[UUID, LiveHostModel])
    sender_lookup: SenderLookup | None = None
    prove_reconciliation: Callable[[UUID, str, str | None, str], HostTurnResult] | None = None
    interrupt_reconciliation: Callable[..., Awaitable[tuple[HostTurnRecord, str]]] | None = None
    usage_activity: ActivityReader | None = None
    on_user_send: UserSendObserver | None = None
    commands: HostCommands | None = None
    labels: OperatorLabels = field(default_factory=OperatorLabels)
    birth_displays: Callable[[UUID], bool] = field(default_factory=lambda: birth_displays((), {}))
    runtime: RouteHandler | None = None
    attached_run_status: ReadRunStatus | None = None
    projection: ProjectionReader | None = None
    operator_access: OperatorAccess = field(default_factory=OperatorAccess)
    attention_focus: Callable[[AttentionFocusIn], Awaitable[JSONAnswer]] | None = None
    _roster: RosterCache[LabelledAgent] = field(default_factory=RosterCache, init=False)

    def __post_init__(self) -> None:
        access = self.operator_access
        access.writes = self.writes
        access.require_agent = self.require_agent
        access.labels = self.labels
        access.roster = self.read_roster
        access.timeline = self._operator_timeline
        access.watch_timeline = self._operator_watch_timeline
        access.send_message = self._operator_send_message
        access.activity = self._operator_activity
        access.history = self._operator_history
        access.questions = self._operator_questions
        access.steps = self._operator_steps
        access.commands = self._operator_commands
        access.files = self._operator_files
        access.write_view = self._operator_write_view
        access.local_send = self._operator_local_send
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
        relay: OperatorRelay | None = None,
    ) -> RouteMap:
        operator = None if relay is None else relay.forward
        access = self.operator_access
        access.peer_roster = None if relay is None else relay.peer_agent_rows
        access.watch_timeline = self._operator_watch_timeline
        if relay is None:
            access.live_roster = None
        else:

            async def live_roster(request: OperatorLiveRosterQuery) -> JSONAnswer:
                return await relay.live_roster(request.model_dump_json(exclude_none=True).encode())

            access.live_roster = live_roster
        if delivery is None:
            access.local_send = None
        else:

            async def local_send(request: AgentSend) -> JSONAnswer:
                return await self._send_message(request, delivery)

            access.local_send = local_send
        endpoint = operator_endpoint(access)
        current = CurrentPlacement(self.writes, self.apply_operator, self.require_agent, operator)
        routes: RouteMap = {}
        for operation in OPERATIONS:
            binding = operation.operator
            if binding is None or binding.local_path is None:
                continue
            if binding.requires == "relay" and relay is None:
                continue
            if binding.requires == "delivery" and delivery is None:
                continue
            if binding.placement == "current":
                handler = current.route(binding)
            elif binding.placement == "routed":
                handler = self._routed(binding, endpoint, operator)
            else:
                handler = self._local_operator_route(endpoint, binding)
            routes["POST", f"/host-local{binding.local_path}"] = _errors(handler)
        routes["POST", "/host-local/turns"] = _errors(self.read_turn)
        routes["POST", "/host-local/cancel"] = _errors(
            self._routed_legacy("cancel", OperatorCancelTurn, self.cancel_turn, operator)
        )
        routes["POST", "/host-local/reconcile"] = _errors(
            current.route_legacy("reconcile", OperatorReconcileTurn)
        )
        routes["POST", "/host-local/settle"] = _errors(
            current.route_legacy("settle", OperatorSettleTurn)
        )
        routes["POST", RUNTIME_CONFIGURE_PATH] = _errors(
            current.route_legacy("configure", OperatorConfigure)
        )
        return routes

    def _local_operator_route(
        self, endpoint: OperatorOperations, binding: OperatorBinding
    ) -> RouteHandler:
        caller = OperatorCaller(self.writes.node.local_node)

        async def route(body: bytes) -> JSONAnswer:
            if binding.local_request is not None:
                _ = binding.local_request.model_validate_json(body)
            return await invoke_operator(
                endpoint,
                caller,
                binding.action or binding.local_path,
                binding.request,
                binding.call,
                body,
                None,
            )

        return route

    def _routed(
        self,
        binding: OperatorBinding,
        endpoint: OperatorOperations,
        operator: OperatorForward | None,
    ) -> RouteHandler:
        local = self._local_operator_route(endpoint, binding)
        action = binding.action
        if operator is None or action is None:
            return local
        request_model = binding.local_request or binding.request

        async def call(body: bytes) -> JSONAnswer:
            request = request_model.model_validate_json(body)
            target = operator_request_agent(request)
            if target is not None:
                result = await operator(action, target, operator_payload(request))
                if result is not None:
                    if action == "send":
                        notify_inserted_user_send(self.on_user_send, target, result)
                    if action == "commands" and result[0] == 503 and self.commands is not None:
                        return await asyncio.to_thread(
                            self.commands.agent_response, harness=self.agents.get(target)
                        )
                    return result
            elif action != "commands":
                raise ValueError(f"operator {action} names no Agent")
            return await local(body)

        return call

    def _routed_legacy(
        self,
        action: OperatorAction,
        model: type[OperatorCancelTurn],
        local: RouteHandler,
        operator: OperatorForward | None,
    ) -> RouteHandler:
        if operator is None:
            return local

        async def call(body: bytes) -> JSONAnswer:
            request = model.model_validate_json(body)
            target = parse_agent_uuid(request.agent)
            result = await operator(
                action, target, request.model_dump_json(exclude_unset=True).encode()
            )
            if result is None:
                return await local(body)
            if action == "send":
                notify_inserted_user_send(self.on_user_send, target, result)
            return result

        return call

    def _turn_repair(self, action: OperatorAction | str) -> RouteHandler:
        if action == "settle":
            return partial(settle_route, self.turns, self.require_agent)
        if action == "configure":
            return self.runtime or _no_runtime
        repair = (self.prove_reconciliation, self.interrupt_reconciliation)
        args = (self.turns, self.agents, self.require_agent, self.local_principal.value, *repair)
        return partial(reconcile_route, *args)

    async def refuse_scoped_operator(self, _body: bytes) -> JSONAnswer:
        return _json(404, {"error": "operator relay is not configured on this Node"})

    def scoped_handler(self, relay: OperatorRelay | None) -> RouteHandler:
        base = _errors(self.refuse_scoped_operator if relay is None else relay.scoped)
        observed = wrap_scoped_send_observer(base, self.on_user_send)
        return wrap_scoped_commands(self.commands, self.agents, observed)

    async def apply_operator(
        self,
        action: OperatorAction,
        agent: UUID,
        body: bytes,
        authorize: HostScopeCheck,
    ) -> JSONAnswer:
        bindings = OPERATIONS.operator_bindings()
        if action in bindings:
            _, binding = bindings[action]
            endpoint = operator_endpoint(self.operator_access)
            caller = OperatorCaller(self.writes.node.local_node)

            async def call(raw: bytes) -> JSONAnswer:
                return await invoke_operator(
                    endpoint,
                    caller,
                    action,
                    binding.request,
                    binding.call,
                    raw,
                    authorize,
                    expected_agent=agent,
                )

            return await _errors(call)(body)

        if action == "cancel":

            async def cancel(raw: bytes) -> JSONAnswer:
                query = OperatorCancelTurn.model_validate_json(raw)
                if query.agent != agent:
                    raise ValueError("operator cancellation targets a different Agent")
                return self._commit_cancel(query, authorize=authorize)

            return await _errors(cancel)(body)

        if action in {"reconcile", "settle", "configure"}:
            return await _errors(self._turn_repair(action))(body)
        raise ValueError(f"unsupported operator action: {action}")

    def _write_chat_view(
        self, request: ChatViewSubmission, authorize: HostScopeCheck
    ) -> JSONAnswer:
        agent = self.require_agent(request.agent)
        born = self.birth_displays(agent)
        with self.writes.local_turn_transaction(agent, write=True, authorize=authorize) as (
            conn,
            _,
        ):
            view = write_chat_view(conn, self.local_principal, request.command, born_displayed=born)
        return _json(
            200,
            {
                "agent": str(agent),
                "operation_key": request.command.operation_key,
                "chat_view": view.model_dump(mode="json"),
            },
        )

    async def _watch_timeline(
        self, request: OperatorScopedWatch, authorize: HostScopeCheck
    ) -> JSONAnswer:
        agent = self.require_agent(request.agent)
        if self.watch is None:
            return _json(404, {"error": "live Chat watch is unavailable"})

        def check_authority() -> None:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize):
                pass

        await asyncio.to_thread(check_authority)
        try:
            page = await self.watch.wait(agent, request.watch.cursor)
        except ConnectionError:
            return _json(503, {"error": "live Chat watch is unavailable"})
        if page.events:
            await asyncio.to_thread(check_authority)
        return 200, page.model_dump_json().encode(), "application/json"

    def require_agent(self, raw: UUID) -> UUID:
        agent = parse_agent_uuid(raw)
        if agent not in self.agents:
            raise PrincipalNotAuthorizedError(str(agent))
        return agent

    async def submit(self, body: bytes) -> JSONAnswer:
        return await self._commit_message(OperatorSubmit.model_validate_json(body))

    async def _commit_message(
        self,
        message: OperatorSubmit,
        *,
        authorize: HostScopeCheck | None = None,
    ) -> JSONAnswer:
        agent = self.require_agent(message.agent)
        operation_key = OperationKey(message.operation_key)
        delivery = message.delivery
        harness = self.agents.get(agent)
        if (
            harness is not None
            and harness is not Harness.MEIVA
            and is_compact_composer_command(message.content)
        ):
            delivery = InboxDelivery.QUEUE
        if (quote := message.quote) is not None:
            if authorize is None:
                return _json(400, {"error": "A quote requires the current conversation scope"})
            prior = InboundRequest(
                agent,
                self.local_principal,
                operation_key,
                "chat",
                message.content,
                host_chat_payload(message.quote),
                **delivery_argument(delivery),
            )
            receipt = await asyncio.to_thread(
                self.writes.peer_inbound_receipt,
                prior,
                commit=False,
                authorize=authorize,
            )
            if receipt is not None:
                return _json(
                    200, send_receipt(receipt.receipt, inserted=False).model_dump(mode="json")
                )
            if not await valid_host_quote(
                self.writes,
                self.local_principal,
                agent,
                quote,
                authorize,
            ):
                return _json(
                    409, {"code": "quote_unavailable", "error": "The quoted message is unavailable"}
                )

        def commit() -> DeliveryResult:
            request = InboundRequest(
                agent,
                self.local_principal,
                operation_key,
                "chat",
                message.content,
                host_chat_payload(message.quote),
                **delivery_argument(delivery),
            )
            result = (
                self.writes.accept(request)
                if authorize is None
                else self.writes.peer_inbound_receipt(request, commit=True, authorize=authorize)
            )
            if result is None:
                raise NotCurrentHostError("operator send returned no committed receipt")
            return result

        result = await asyncio.to_thread(commit)
        if result.inserted:
            self._timeline_changed(agent)
            if self.on_user_send is not None:
                self.on_user_send(agent, operation_key=result.receipt.inbox_operation_id)
        return _json(
            200, send_receipt(result.receipt, inserted=result.inserted).model_dump(mode="json")
        )

    def _timeline_changed(self, agent: UUID) -> None:
        if self.watch is not None:
            self.watch.publish(agent, TimelineHead())

    async def read_turn(self, body: bytes) -> JSONAnswer:
        query = OperatorReadTurn.model_validate_json(body)
        agent = self.require_agent(query.agent)
        reader = self.projection_reader
        entry = await asyncio.to_thread(
            reader.read_projected_entry, agent, query.inbox_id, authorize=None
        )
        if entry is None:
            return _json(404, {"error": "turn not yet claimed"})
        response = await render_read_turn(reader, agent, entry, authorize=None)
        status = 503 if response.get("reply_unavailable") else 200
        return _json(status, response)

    async def cancel_turn(self, body: bytes) -> JSONAnswer:
        return self._commit_cancel(OperatorCancelTurn.model_validate_json(body))

    def _commit_cancel(
        self, query: OperatorCancelTurn, *, authorize: HostScopeCheck | None = None
    ) -> JSONAnswer:
        agent = self.require_agent(query.agent)
        record = self.turns.request_cancel(agent, int(query.inbox_id), authorize=authorize)
        return _json(
            200,
            {
                "agent": str(agent),
                "inbox_id_decimal": str(record.inbox_id),
                "status": record.status.value,
                "cancel_requested": record.cancel_requested,
            },
        )

    async def read_roster(self) -> LocalRoster:
        def snapshot() -> LocalRoster:
            agents: list[dict[str, object]] = []
            archived: list[str] = []
            candidates = sorted(self.agents.keys() | self.inactive_agents)
            for agent, label in self.writes.read_roster_snapshots(
                candidates, labelled_agent(self.labels.birth), cache=self._roster
            ):
                harness = self.agents.get(agent)
                if harness is None:
                    archived.append(str(agent))
                else:
                    alias = None if self.aliases is None else self.aliases.by_agent.get(agent)
                    birth = self.managed_births.get(agent)
                    if birth is not None:
                        alias = birth.alias
                    model = self.models.get(agent)
                    agents.append(
                        {
                            "agent": agent,
                            "harness": harness.value,
                            "node": self.writes.node.local_node,
                            "display_to_user": self.birth_displays(agent),
                            "alias": alias,
                            "label": label,
                            **({"host_model": model.model_dump()} if model else {}),
                        }
                    )
            return [
                (row, agents[index]) for index, row in read_roster_rows(agents, _log.warning)
            ], archived

        return await asyncio.to_thread(snapshot)

    async def read_agent_rows(self) -> tuple[RosterAgent, ...]:
        agents, _ = await self.read_roster()
        return tuple(row for row, _ in agents)

    async def agent_by_alias(self, alias: int) -> UUID | None:
        if self.lookup_number is not None:
            return await asyncio.to_thread(self.lookup_number, alias)
        return None if self.aliases is None else self.aliases.by_alias.get(alias)

    async def read_timeline(self, body: bytes) -> JSONAnswer:
        return await self._query_timeline(OperatorTimelinePage.model_validate_json(body))

    async def read_self_timeline(self, agent: UUID, request: ReadSelfTimeline) -> LiveTimelinePage:
        def require_active(state: AuthorityState) -> None:
            if not state.writable:
                raise NotCurrentHostError("Timeline requires an active local Agent")

        query = OperatorTimelinePage(
            agent=agent,
            limit=request.limit,
            order="desc",
            before=request.before,
            before_prior_id=request.before_prior_id or "latest",
        )
        status, response, _ = await self._query_timeline(query, authorize=require_active)
        if status != 200:
            raise ValueError("Timeline page is unavailable")
        return LiveTimelinePage.model_validate_json(response)

    async def _attached_timeline_page(
        self,
        agent: UUID,
        query: OperatorTimelinePage,
        plan: TimelineRequestPlan,
        authorize: HostScopeCheck | None,
    ) -> JSONAnswer | None:
        try:
            attached = await attached_chat_page(
                self.writes,
                agent,
                before=plan.live_cursor if plan.attached_cursor else None,
                limit=query.limit,
                operator=self.local_principal.value,
                authorize=authorize,
                clock=self.projection_reader.now,
                read_status=self.attached_run_status,
            )
        except AttachedCursorStaleError:
            return _json(409, {"code": "attached_cursor_stale", "error": "Attached Chat changed"})
        return None if attached is None else _json(200, attached)

    async def _query_timeline(
        self, query: OperatorTimelinePage, *, authorize: HostScopeCheck | None = None
    ) -> JSONAnswer:
        agent = self.require_agent(query.agent)
        plan = plan_timeline_request(query)
        if plan.prior_window:
            verify_prior_request(query, authorize)
            prior = await prior_window_page(self.writes, agent, query, authorize)
            return _json(200, {"entries": [], "next_cursor": None, **prior})
        if plan.managed_cursor and await asyncio.to_thread(self.writes.client_owned, agent):
            raise ValueError("timeline cursor belongs to another home")
        if plan.needs_attached:
            attached = await self._attached_timeline_page(agent, query, plan, authorize)
            if attached is not None:
                return attached
        if query.before_prior_id is not None:
            verify_prior_request(query, authorize)
        return await self._live_timeline(agent, query, authorize)

    async def _live_timeline(
        self, agent: UUID, query: OperatorTimelinePage, authorize: HostScopeCheck | None
    ) -> JSONAnswer:
        descending = query.order == "desc"
        cursor_text = query.before if descending else query.after
        cursor = None if cursor_text is None else TimelineCursor.decode(cursor_text).seq
        reader = self.projection_reader
        candidates = await asyncio.to_thread(
            read_timeline_candidates,
            reader,
            agent,
            cursor=cursor,
            descending=descending,
            limit=query.limit,
            authorize=authorize,
            replay_work=authorize is not None,
        )
        rendered = await render_timeline_entries(
            reader,
            agent,
            candidates,
            self.local_principal,
            authorize,
            sender_lookup=self.sender_lookup,
            limit=query.limit,
            bounded=authorize is not None and descending and query.before_prior_id == "latest",
        )
        prior = await prior_timeline_fields(
            self.writes, agent, query, rendered.next_cursor, authorize
        )
        payload: dict[str, object] = {
            "entries": rendered.entries,
            "next_cursor": rendered.next_cursor,
            **prior,
        }
        if query.before_prior_id == "latest" and query.before is None:
            payload["server_now"] = reader.now().astimezone(UTC).isoformat()
        return _json(200, payload)

    async def _send_message(self, message: AgentSend, delivery: AgentMessageDelivery) -> JSONAnswer:
        source = self.require_agent(message.source)
        target = parse_agent_uuid(message.agent)
        key = OperationKey(message.operation_key)
        result = await asyncio.to_thread(
            delivery.enqueue, source, target, key, message.content, kind="chat"
        )
        return _json(
            200,
            {
                "source": str(result.source),
                "agent": str(result.target),
                "operation_key": result.operation_key.value,
                "queued": result.receipt is None,
                "receipt": (
                    None
                    if result.receipt is None
                    else _receipt(result.receipt).model_dump(mode="json")
                ),
            },
        )


def local_operator_routes(
    routes: LocalRoutes, delivery: AgentMessageDelivery | None, relay: OperatorRelay | None
) -> RouteMap:
    built = routes.build(delivery, relay=relay)
    scoped = {("POST", OPERATOR_SCOPED_PATH): routes.scoped_handler(relay)}
    return with_agent_refs({**built, **scoped}, routes.agent_by_alias)


async def _no_runtime(_raw: bytes) -> JSONAnswer:
    return _json(404, {"error": "runtime overrides need an external harness host"})


def operator_worker_identities(
    config: HostConfig,
    aliases: LegacyAgentAliases | None,
    roster: Mapping[UUID, Harness],
) -> dict[UUID, WorkerIdentity]:
    workers: dict[UUID, WorkerIdentity] = {}
    for entry in config.agents:
        if entry.agent not in roster:
            continue
        worker: WorkerIdentity | None = None
        if entry.managed_birth is not None:
            worker = managed_worker(entry.managed_birth, entry.model)
        elif entry.directory_facts is not None and aliases is not None:
            worker = directory_worker(entry, entry.directory_facts, aliases)
        if worker is not None:
            workers[entry.agent] = worker
    return workers
