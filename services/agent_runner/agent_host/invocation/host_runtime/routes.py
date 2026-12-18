import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from functools import partial
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from base.agents.history.live_timeline import LiveTimelinePage
from base.agents.inbox.host_write import (
    AgentFrozenError,
    DeliveryResult,
    InboundRequest,
    LegacyOperatorRetryError,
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
from base.api_contracts.live_chat import TimelineHead, is_chat_view_action
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.daemon.health import RouteHandler
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.external.host_commands import (
    HostCommands,
    apply_operator_commands,
    read_host_commands,
    wrap_scoped_commands,
)
from services.agent_runner.agent_host.invocation.host_local import (
    ClientOwnedError,
    HostLocalWrites,
    RosterCache,
)
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostScopeCheck,
    HostTurnRecord,
    HostTurnResult,
)

from .config import ManagedBirthFacts, NodeConfig, StrictJSON
from .history import HistoryEvidenceUnavailableError, read_history, read_verified_directory_facts
from .interactions.external_http import (
    ExternalHttpBridge,
    handle_external_http_action,
    wrap_scoped_handler,
)
from .interactions.file_routes import OperatorFiles
from .interactions.operator_contracts import (
    RUNTIME_CONFIGURE_PATH,
    AgentSend,
    OperatorActivityQuery,
    OperatorAgentTarget,
    OperatorAnswerQuestions,
    OperatorCancelTurn,
    OperatorConfigure,
    OperatorHistory,
    OperatorLabel,
    OperatorReadTurn,
    OperatorReconcileTurn,
    OperatorScopedWatch,
    OperatorSettleTurn,
    OperatorSubmit,
    OperatorTimelinePage,
    RoutedOperatorRequest,
    operator_json,
    operator_receipt,
)
from .interactions.operator_routing.agent_ref import with_agent_refs
from .interactions.operator_routing.cluster_roster import LocalRoster, cluster_roster
from .interactions.operator_routing.current_placement import CurrentPlacement
from .interactions.operator_routing.label_route import OperatorLabels, write_operator_label
from .interactions.operator_routing.settle_route import reconcile_route, settle_route
from .interactions.prior_timeline import (
    prior_timeline_fields,
    prior_window_page,
    verify_prior_request,
)
from .interactions.questions import HostQuestions, apply_operator_questions
from .interactions.quote_admission import valid_host_quote
from .interactions.steps import HostSteps, apply_operator_steps
from .interactions.timeline_turn import (
    SenderLookup,
    render_timeline_entries,
    render_turn,
    with_cli_turns,
)
from .interactions.usage_ledger import ActivityReader, dispatch_activity_query
from .peer.agent_label import LabelledPlacement, birth_displays, labelled_placement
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
    (AgentFrozenError, 503, {"error": "local host is unavailable"}),
    (NotCurrentHostError, 503, {"error": "local host is unavailable"}),
    (
        PriorChatCursorStaleError,
        409,
        {"code": "prior_cursor_stale", "error": "prior message cursor is stale"},
    ),
    (PriorChatPageUnavailableError, 503, {"error": "prior message page is unavailable"}),
    (HistoryEvidenceUnavailableError, 503, {"error": "migration history evidence is unavailable"}),
    (HostTurnNotFoundError, 404, {"error": "turn has not been claimed"}),
    (
        LegacyOperatorRetryError,
        409,
        {
            "error": "legacy operator operation is fenced for reconciliation",
            "code": "legacy_operation_fenced",
        },
    ),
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
class LocalRoutes:
    writes: HostLocalWrites
    turns: HostTurnExecutor
    agents: Mapping[UUID, Harness]
    local_principal: OriginPrincipal
    history_receipts: Mapping[UUID, str]
    euid: int
    history_reference_receipts: Mapping[UUID, str]
    blocked_history_receipts: Mapping[UUID, str]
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
    external_bridge: ExternalHttpBridge | None = None
    on_user_send: UserSendObserver | None = None
    commands: HostCommands | None = None
    labels: OperatorLabels = field(default_factory=OperatorLabels)
    birth_displays: Callable[[UUID], bool] = field(default_factory=lambda: birth_displays((), {}))
    runtime: RouteHandler | None = None
    _roster: RosterCache[LabelledPlacement] = field(default_factory=RosterCache, init=False)

    def build(
        self,
        delivery: AgentMessageDelivery | None,
        *,
        relay: OperatorRelay | None = None,
    ) -> RouteMap:
        operator = None if relay is None else relay.forward
        activity = partial(dispatch_activity_query, self.usage_activity, self.require_agent)
        current = CurrentPlacement(
            self.writes, self.apply_operator, self.require_agent, self.external_bridge, operator
        ).route
        routes = {
            ("POST", "/host-local/inbox"): self._routed(
                "send", OperatorSubmit, self.submit, operator
            ),
            ("POST", "/host-local/turns"): _errors(self.read_turn),
            ("POST", "/host-local/cancel"): self._routed(
                "cancel", OperatorCancelTurn, self.cancel_turn, operator
            ),
            ("POST", "/host-local/roster"): _errors(cluster_roster(self.read_roster, relay)),
            ("POST", "/host-local/timeline"): self._routed(
                "timeline", OperatorTimelinePage, self.read_timeline, operator
            ),
            ("POST", "/host-local/activity"): self._routed(
                "activity", OperatorActivityQuery, activity, operator
            ),
            ("POST", "/host-local/history"): _errors(self.read_history),
            ("POST", "/host-local/questions"): _errors(current("questions", OperatorAgentTarget)),
            ("POST", "/host-local/answer_questions"): _errors(
                current("answer_questions", OperatorAnswerQuestions)
            ),
            ("POST", "/host-local/steps"): _errors(current("steps", OperatorAgentTarget)),
            ("POST", "/host-local/label"): _errors(current("label", OperatorLabel)),
            ("POST", "/host-local/reconcile"): _errors(current("reconcile", OperatorReconcileTurn)),
            ("POST", "/host-local/settle"): _errors(current("settle", OperatorSettleTurn)),
            ("POST", RUNTIME_CONFIGURE_PATH): _errors(current("configure", OperatorConfigure)),
            ("POST", "/host-local/commands"): _errors(
                partial(
                    read_host_commands,
                    self.commands,
                    self.agents,
                    self.require_agent,
                    resolve_external=self._ext_resolver(),
                    operator=operator,
                )
            ),
            ("POST", "/host-local/operator-live-agents"): _errors(self.local_external_roster)
            if relay is None
            else relay.live_roster,
        }
        if delivery is not None:
            routes["POST", "/host-local/send"] = _errors(partial(self.send, delivery=delivery))
        return routes

    def _turn_repair(self, action: OperatorAction) -> RouteHandler:
        if action == "settle":
            return partial(settle_route, self.turns, self.require_agent)
        if action == "configure":
            return self.runtime or _no_runtime
        repair = (self.prove_reconciliation, self.interrupt_reconciliation)
        args = (self.turns, self.agents, self.require_agent, self.local_principal.value, *repair)
        return partial(reconcile_route, *args)

    def _routed(
        self,
        action: OperatorAction,
        model: type[RoutedOperatorRequest],
        local: RouteHandler,
        operator: OperatorForward | None,
    ) -> RouteHandler:
        if operator is None:
            return _errors(local)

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

        return _errors(call)

    async def local_external_roster(self, body: bytes) -> JSONAnswer:
        _ = StrictJSON.model_validate_json(body)
        bridge = self.external_bridge
        agents = (
            [] if bridge is None else await asyncio.to_thread(bridge.list_node_roster, live=True)
        )
        return _json(200, {"agents": agents})

    async def refuse_scoped_operator(self, _body: bytes) -> JSONAnswer:
        return _json(404, {"error": "operator relay is not configured on this Node"})

    def scoped_handler(self, relay: OperatorRelay | None) -> RouteHandler:
        base = wrap_scoped_handler(
            self.external_bridge,
            self.refuse_scoped_operator if relay is None else relay.scoped,
            _errors,
        )
        observed = wrap_scoped_send_observer(base, self.on_user_send)
        return wrap_scoped_commands(
            self.commands, self.agents, observed, resolve_external=self._ext_resolver()
        )

    def _ext_resolver(self) -> Callable[[str], object | None] | None:
        return None if self.external_bridge is None else self.external_bridge.resolve_external

    async def apply_operator(
        self,
        action: OperatorAction,
        agent: UUID,
        body: bytes,
        authorize: HostScopeCheck,
    ) -> JSONAnswer:
        if is_chat_view_action(action):

            async def change_view(raw: bytes) -> JSONAnswer:
                request = ChatViewSubmission.model_validate_json(raw)
                if request.agent != agent or request.command.action != action:
                    raise ValueError("operator view change differs from its scoped action")
                return await asyncio.to_thread(self._write_chat_view, request, authorize)

            return await _errors(change_view)(body)

        if action == "activity":
            return await _errors(
                partial(
                    dispatch_activity_query,
                    self.usage_activity,
                    self.require_agent,
                    expected_agent=agent,
                    authorize=authorize,
                )
            )(body)

        if action == "commands":
            return await _errors(
                lambda raw: apply_operator_commands(
                    self.commands, self.agents, self.require_agent, agent=agent, body=raw
                )
            )(body)

        if action == "label":
            args = (self.writes, self.require_agent, self.labels, agent, authorize)
            return await _errors(partial(write_operator_label, *args))(body)

        if action in {"reconcile", "settle", "configure"}:
            return await _errors(self._turn_repair(action))(body)

        if action == "steps":
            return await _errors(
                lambda raw: asyncio.to_thread(
                    apply_operator_steps,
                    self.steps,
                    self.require_agent,
                    agent=agent,
                    body=raw,
                    authorize=authorize,
                )
            )(body)

        async def call(raw: bytes) -> JSONAnswer:
            if action in {"questions", "answer_questions"}:
                return await apply_operator_questions(
                    self.questions,
                    self.local_principal,
                    self.require_agent,
                    self._timeline_changed,
                    action=action,
                    agent=agent,
                    body=raw,
                    authorize=authorize,
                )
            if action in ("workspace_document", "workspace_files", "attachment"):
                _ = self.require_agent(agent)
                alias = None if self.aliases is None else self.aliases.by_agent.get(agent)
                files = OperatorFiles(
                    self.writes,
                    self.local_principal,
                    agent,
                    self.workspaces.get(agent),
                    authorize,
                    self.linked_files,
                    self.turns.read_reply,
                    alias,
                    partial(self._timeline_changed, agent),
                )
                return await files.respond(action, raw)
            if action == "send":
                message = OperatorSubmit.model_validate_json(raw)
                if message.agent != agent:
                    raise ValueError("operator input targets a different Agent")
                return await self._commit_message(message, authorize=authorize)
            if action == "cancel":
                query = OperatorCancelTurn.model_validate_json(raw)
                if query.agent != agent:
                    raise ValueError("operator cancellation targets a different Agent")
                return self._commit_cancel(query, authorize=authorize)
            if "watch" in json.loads(raw):
                request = OperatorScopedWatch.model_validate_json(raw)
                if request.agent != agent:
                    raise ValueError("operator watch targets a different Agent")
                return await self._watch_timeline(request, authorize)
            timeline = OperatorTimelinePage.model_validate_json(raw)
            if timeline.agent != agent:
                raise ValueError("operator timeline targets a different Agent")
            return await self._query_timeline(timeline, authorize=authorize)

        return await _errors(call)(body)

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
        ext = await handle_external_http_action(
            self.external_bridge,
            "send",
            parse_agent_uuid(message.agent),
            message.model_dump_json().encode(),
        )
        if ext is not None:
            return ext
        agent = self.require_agent(message.agent)
        operation_key = OperationKey(message.operation_key)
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
            )
            receipt = await asyncio.to_thread(
                self.writes.peer_inbound_receipt,
                prior,
                commit=False,
                authorize=authorize,
            )
            if receipt is not None:
                return _json(200, {**_receipt(receipt.receipt), "inserted": False})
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
        return _json(200, {**_receipt(result.receipt), "inserted": result.inserted})

    def _timeline_changed(self, agent: UUID) -> None:
        if self.watch is not None:
            self.watch.publish(agent, TimelineHead())

    async def read_turn(self, body: bytes) -> JSONAnswer:
        query = OperatorReadTurn.model_validate_json(body)
        agent = self.require_agent(query.agent)
        turn = await asyncio.to_thread(self.turns.read, agent, query.inbox_id)
        if turn is None:
            return _json(404, {"error": "turn not yet claimed"})
        response = await render_turn(self.turns, agent, turn)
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
            candidates = sorted(self.agents.keys() | self.history_receipts.keys())
            for placement, label in self.writes.read_roster_snapshots(
                candidates, labelled_placement(self.labels.birth), cache=self._roster
            ):
                agent = placement.agent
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
            if self.external_bridge is not None:
                external = self.external_bridge.list_node_roster(live=False)
                agents.extend({**row, "display_to_user": True} for row in external)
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
        agent = None if self.aliases is None else self.aliases.by_alias.get(alias)
        if agent is None and self.external_bridge is not None:
            ext = await asyncio.to_thread(self.external_bridge.resolve_external, alias)
            if ext is not None:
                return UUID(ext.uuid)
        return agent

    async def read_timeline(self, body: bytes) -> JSONAnswer:
        return await self._query_timeline(OperatorTimelinePage.model_validate_json(body))

    async def read_self_timeline(self, agent: UUID, request: ReadSelfTimeline) -> LiveTimelinePage:
        def require_active(_trust: ClusterTrust, state: AuthorityState) -> None:
            if not state.writable:
                raise NotCurrentHostError("Timeline requires an active local Agent")

        query = OperatorTimelinePage(
            agent=agent,
            limit=request.limit,
            order="desc",
            before_id=request.before_id,
            before_prior_id=request.before_prior_id or "latest",
        )
        status, response, _ = await self._query_timeline(query, authorize=require_active)
        if status != 200:
            raise ValueError("Timeline page is unavailable")
        return LiveTimelinePage.model_validate_json(response)

    async def _query_timeline(
        self, query: OperatorTimelinePage, *, authorize: HostScopeCheck | None = None
    ) -> JSONAnswer:
        ext = await handle_external_http_action(
            self.external_bridge,
            "timeline",
            parse_agent_uuid(query.agent),
            query.model_dump_json(exclude_unset=True).encode(),
        )
        if ext is not None:
            return ext
        agent = self.require_agent(query.agent)
        if query.before_prior_id is not None:
            verify_prior_request(query, authorize)
            if query.before_prior_id != "latest":
                prior = await prior_window_page(self.writes, agent, query, authorize)
                return _json(200, {"entries": [], "next_before_id": None, **prior})
        return await self._live_timeline(agent, query, authorize)

    async def _live_timeline(
        self, agent: UUID, query: OperatorTimelinePage, authorize: HostScopeCheck | None
    ) -> JSONAnswer:
        descending = query.order == "desc"
        if (descending and "after_id" in query.model_fields_set) or (
            not descending and query.before_id is not None
        ):
            raise ValueError("timeline cursor must match its order")
        page = await asyncio.to_thread(
            self.turns.read_page,
            agent,
            after_id=query.after_id,
            before_id=query.before_id,
            descending=descending,
            limit=query.limit + 1,
            authorize=authorize,
            replay_work=authorize is not None,
        )
        more, cursor = len(page) > query.limit, query.before_id if descending else query.after_id
        placement = await asyncio.to_thread(
            with_cli_turns,
            self.turns,
            agent,
            page[: query.limit],
            cursor=cursor,
            beyond=page[-1].fact.receipt.inbox_id if more else None,
            descending=descending,
            authorize=authorize,
        )
        rendered = await render_timeline_entries(
            self.turns,
            agent,
            placement,
            self.local_principal,
            authorize,
            sender_lookup=self.sender_lookup,
            bounded=authorize is not None and descending and query.before_prior_id == "latest",
            more=more,
        )
        next_id = rendered.next_id
        cursor = "next_before_id" if descending else "next_after_id"
        prior = await prior_timeline_fields(self.writes, agent, query, next_id, authorize)
        payload: dict[str, object] = {"entries": rendered.entries, cursor: next_id, **prior}
        if rendered.leading_cli_turns:
            payload["leading_cli_turns"] = rendered.leading_cli_turns
        if query.before_prior_id == "latest" and query.before_id is None:
            payload["server_now"] = self.turns.now().astimezone(UTC).isoformat()
        return _json(200, payload)

    async def read_history(self, body: bytes) -> JSONAnswer:
        query = OperatorHistory.model_validate_json(body)
        agent = parse_agent_uuid(query.agent)
        if agent not in self.history_receipts:
            _ = self.require_agent(agent)
        rows = await asyncio.to_thread(
            read_history,
            self.writes,
            self.history_receipts,
            agent,
            after_id=int(query.after_id),
            limit=query.limit + 1,
            euid=self.euid,
            reference_digest=self.history_reference_receipts.get(agent),
            blocked_history_digest=self.blocked_history_receipts.get(agent),
            signed_alias=None if self.aliases is None else self.aliases.by_agent.get(agent),
        )
        entries = rows[: query.limit]
        next_id = entries[-1]["publication_id"] if len(rows) > query.limit else None
        return _json(200, {"entries": entries, "next_after_id": next_id})

    async def send(self, body: bytes, delivery: AgentMessageDelivery) -> JSONAnswer:
        message = AgentSend.model_validate_json(body)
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
                "receipt": None if result.receipt is None else _receipt(result.receipt),
            },
        )


def local_operator_routes(
    routes: LocalRoutes, delivery: AgentMessageDelivery | None, relay: OperatorRelay | None
) -> RouteMap:
    built = routes.build(delivery, relay=relay)
    scoped = {("POST", "/host-local/operator-scoped"): routes.scoped_handler(relay)}
    return with_agent_refs({**built, **scoped}, routes.agent_by_alias)


async def _no_runtime(_raw: bytes) -> JSONAnswer:
    return _json(404, {"error": "runtime overrides need an external harness host"})


def operator_worker_identities(
    config: NodeConfig,
    writes: HostLocalWrites,
    aliases: LegacyAgentAliases | None,
    roster: Mapping[UUID, Harness],
    *,
    euid: int,
) -> dict[UUID, WorkerIdentity]:
    workers: dict[UUID, WorkerIdentity] = {}
    for entry in config.agents:
        if entry.agent not in roster:
            continue
        worker: WorkerIdentity | None = None
        if entry.managed_birth is not None:
            worker = managed_worker(entry.managed_birth, entry.model)
        elif aliases is not None:
            facts = entry.directory_facts
            alias = aliases.by_agent.get(entry.agent)
            src_sha, rcpt_sha = entry.directory_source_sha256, entry.migration_receipt_sha256
            if facts is None and alias is not None and src_sha is not None and rcpt_sha is not None:
                with writes.local_history_snapshot(entry.agent) as (conn, directory, chain):
                    facts = read_verified_directory_facts(
                        conn,
                        directory,
                        entry.agent,
                        chain,
                        rcpt_sha,
                        src_sha,
                        alias=alias,
                        euid=euid,
                    )
            if facts is not None:
                worker = directory_worker(entry, facts, aliases)
        if worker is not None:
            workers[entry.agent] = worker
    return workers
