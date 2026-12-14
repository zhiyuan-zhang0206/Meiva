import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import UUID

from pydantic import ValidationError

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    DeliveryResult,
    InboundRequest,
    LegacyOperatorRetryError,
    NotCurrentOwnerError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
)
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.incarnation.prior_messages import (
    PriorChatCursorStaleError,
    PriorChatPage,
    PriorChatPageUnavailableError,
    read_prior_chat,
    read_prior_chat_page,
)
from base.agents.messages.quote import owner_chat_payload
from base.agents.to_user.owner_links import LinkedFilePolicy
from base.agents.upload_delivery.owner_attachments import AttachmentConflictError
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import TimelineHead, is_chat_view_action
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.daemon.health import RouteHandler
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.external.owner_agy_background import (
    OwnerAgyBackground,
)
from services.agent_runner.agent_host.invocation.owner_local import (
    OwnerLocalWrites,
)
from services.agent_runner.agent_host.invocation.owner_turn import (
    OwnerTurnExecutor,
    OwnerTurnGenerationMismatchError,
    OwnerTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerScopeCheck,
    OwnerTurnResult,
    OwnerTurnStatus,
)

from .config import ManagedBirthFacts, NodeConfig, StrictJSON
from .history import HistoryEvidenceUnavailableError, read_history, read_verified_directory_facts
from .interactions.file_routes import OperatorFiles
from .interactions.operator_contracts import (
    AgentSend,
    OperatorAgentTarget,
    OperatorAnswerQuestions,
    OperatorCancelTurn,
    OperatorHistory,
    OperatorReadTurn,
    OperatorReconcileTurn,
    OperatorResolveAlias,
    OperatorScopedWatch,
    OperatorSubmit,
    OperatorTimelinePage,
    OperatorTimelineTail,
)
from .interactions.operator_contracts import (
    operator_json as _json,
)
from .interactions.operator_contracts import (
    operator_receipt as _receipt,
)
from .interactions.questions import OwnerQuestions, ResolvedQuestions
from .interactions.quote_admission import valid_owner_quote
from .interactions.timeline_turn import render_timeline_entry, render_turn
from .peer.chat_view import ChatViewSubmission, write_chat_view
from .peer.live_chat import LiveChatWatch
from .peer.operator_activity import WorkerIdentity, directory_worker, managed_worker
from .peer.operator_relay import OperatorRelay
from .peer.operator_wire import OperatorAction

_log = logging.getLogger(__name__)
type JSONAnswer = tuple[int, bytes, str]
type RouteMap = dict[tuple[str, str], RouteHandler]
type OperatorForward = Callable[[OperatorAction, UUID, bytes], Awaitable[JSONAnswer | None]]


def _errors(route: Callable[[bytes], Awaitable[JSONAnswer]]) -> RouteHandler:
    async def handle(body: bytes) -> JSONAnswer:
        try:
            return await route(body)
        except ValidationError:
            return _json(400, {"error": "invalid request payload"})
        except PrincipalNotAuthorizedError:
            return _json(404, {"error": "agent is not registered on this owner"})
        except (
            AgentFrozenError,
            NotCurrentOwnerError,
            StaleOwnerRouteError,
            UnprovenFutureRouteError,
        ):
            return _json(503, {"error": "local owner is unavailable"})
        except PriorChatCursorStaleError:
            return _json(
                409, {"code": "prior_cursor_stale", "error": "prior message cursor is stale"}
            )
        except PriorChatPageUnavailableError:
            return _json(503, {"error": "prior message page is unavailable"})
        except HistoryEvidenceUnavailableError:
            return _json(503, {"error": "migration history evidence is unavailable"})
        except OwnerTurnNotFoundError:
            return _json(404, {"error": "turn has not been claimed"})
        except OwnerTurnGenerationMismatchError:
            return _json(409, {"error": "turn placement generation has changed"})
        except LegacyOperatorRetryError:
            return _json(
                409,
                {
                    "error": "legacy operator operation is fenced for reconciliation",
                    "code": "legacy_operation_fenced",
                },
            )
        except AttachmentConflictError:
            return _json(409, {"error": "attachment operation identifies different content"})
        except OperationKeyConflictError:
            return _json(409, {"error": "operation key identifies another message"})
        except ValueError:
            return _json(400, {"error": "invalid request values"})

    return handle


@dataclass(frozen=True, slots=True)
class LocalRoutes:
    writes: OwnerLocalWrites
    turns: OwnerTurnExecutor
    agents: Mapping[UUID, Harness]
    local_principal: OriginPrincipal
    history_receipts: Mapping[UUID, str]
    euid: int
    history_reference_receipts: Mapping[UUID, str]
    blocked_history_receipts: Mapping[UUID, str]
    agy_background: OwnerAgyBackground | None = None
    aliases: LegacyAgentAliases | None = None
    managed_births: Mapping[UUID, ManagedBirthFacts] = field(
        default_factory=dict[UUID, ManagedBirthFacts]
    )
    lookup_number: Callable[[int], UUID | None] | None = None
    watch: LiveChatWatch | None = None
    workspaces: Mapping[UUID, Path] = field(default_factory=dict[UUID, Path])
    linked_files: LinkedFilePolicy | None = None
    questions: OwnerQuestions | None = None

    prove_reconciliation: Callable[[UUID, str, str | None, str], OwnerTurnResult] | None = None

    def build(
        self,
        delivery: AgentMessageDelivery | None,
        *,
        operator: OperatorForward | None = None,
        operator_roster: RouteHandler | None = None,
    ) -> RouteMap:
        routes = {
            ("POST", "/owner-local/inbox"): self._routed(
                "send", OperatorSubmit, self.submit, operator
            ),
            ("POST", "/owner-local/turns"): _errors(self.read_turn),
            ("POST", "/owner-local/cancel"): self._routed(
                "cancel", OperatorCancelTurn, self.cancel_turn, operator
            ),
            ("POST", "/owner-local/roster"): _errors(self.read_roster),
            ("POST", "/owner-local/timeline"): self._routed(
                "timeline", OperatorTimelinePage, self.read_timeline, operator
            ),
            ("POST", "/owner-local/history"): _errors(self.read_history),
            ("POST", "/owner-local/background"): _errors(self.read_background),
            ("POST", "/owner-local/resolve-alias"): _errors(self.resolve_alias),
            ("POST", "/owner-local/operator-live-agents"): operator_roster
            or self.empty_operator_roster,
        }
        if self.prove_reconciliation is not None:
            routes["POST", "/owner-local/reconcile"] = _errors(self.reconcile_turn)
        if delivery is not None:

            async def send(body: bytes) -> JSONAnswer:
                return await self.send(body, delivery)

            routes["POST", "/owner-local/send"] = _errors(send)
        return routes

    def _routed(
        self,
        action: OperatorAction,
        model: type[OperatorSubmit | OperatorCancelTurn | OperatorTimelinePage],
        local: RouteHandler,
        operator: OperatorForward | None,
    ) -> RouteHandler:
        if operator is None:
            return _errors(local)

        async def call(body: bytes) -> JSONAnswer:
            request = model.model_validate_json(body)
            result = await operator(
                action,
                parse_agent_uuid(request.agent),
                request.model_dump_json(exclude_unset=True).encode(),
            )
            return await local(body) if result is None else result

        return _errors(call)

    async def empty_operator_roster(self, body: bytes) -> JSONAnswer:
        _ = StrictJSON.model_validate_json(body)
        return _json(200, {"agents": []})

    async def refuse_scoped_operator(self, _body: bytes) -> JSONAnswer:
        return _json(404, {"error": "operator relay is not granted for this Agent"})

    def _linked_policy(self, workspace: Path | None) -> LinkedFilePolicy | None:
        if self.linked_files is None or workspace is None:
            return None
        roots = (path for path in self.workspaces.values() if path != workspace)
        return replace(self.linked_files, sibling_workspaces=tuple(roots))

    async def apply_operator(
        self,
        action: OperatorAction,
        agent: UUID,
        generation: int,
        body: bytes,
        authorize: OwnerScopeCheck,
    ) -> JSONAnswer:
        if is_chat_view_action(action):

            async def change_view(raw: bytes) -> JSONAnswer:
                request = ChatViewSubmission.model_validate_json(raw)
                if request.agent != agent or request.command.action != action:
                    raise ValueError("operator view change differs from its scoped action")
                return await asyncio.to_thread(
                    self._write_chat_view, request, generation, authorize
                )

            return await _errors(change_view)(body)

        async def call(raw: bytes) -> JSONAnswer:
            if action in {"questions", "answer_questions"}:
                return await self._apply_questions(action, agent, generation, raw, authorize)
            if action in ("workspace_document", "workspace_files", "attachment"):
                _ = self.require_agent(agent)
                workspace = self.workspaces.get(agent)
                alias = None if self.aliases is None else self.aliases.by_agent.get(agent)
                files = OperatorFiles(
                    self.writes,
                    self.local_principal,
                    agent,
                    generation,
                    workspace,
                    authorize,
                    self._linked_policy(workspace),
                    self.turns.read_reply,
                    alias,
                    partial(self._timeline_changed, agent, generation),
                )
                return await files.respond(action, raw)
            if action == "send":
                message = OperatorSubmit.model_validate_json(raw)
                if message.agent != agent:
                    raise ValueError("operator input targets a different Agent")
                return await self._commit_message(
                    message, generation=generation, authorize=authorize
                )
            if action == "cancel":
                query = OperatorCancelTurn.model_validate_json(raw)
                if query.agent != agent or query.generation != generation:
                    raise OwnerTurnGenerationMismatchError("operator cancellation scope changed")
                return self._commit_cancel(query, authorize=authorize)
            if "watch" in json.loads(raw):
                request = OperatorScopedWatch.model_validate_json(raw)
                if request.agent != agent:
                    raise ValueError("operator watch targets a different Agent")
                return await self._watch_timeline(request, generation, authorize)
            timeline = OperatorTimelinePage.model_validate_json(raw)
            if timeline.agent != agent:
                raise ValueError("operator timeline targets a different Agent")
            if timeline.scope_generation is not None and timeline.scope_generation != generation:
                raise OwnerTurnGenerationMismatchError("operator timeline scope changed")
            return await self._query_timeline(timeline, authorize=authorize)

        return await _errors(call)(body)

    def _write_chat_view(
        self, request: ChatViewSubmission, generation: int, authorize: OwnerScopeCheck
    ) -> JSONAnswer:
        agent = self.require_agent(request.agent)
        with self.writes.local_turn_transaction(agent, write=True, authorize=authorize) as (
            conn,
            _,
        ):
            view = write_chat_view(conn, generation, self.local_principal, request.command)
        return _json(
            200,
            {
                "agent": str(agent),
                "generation": generation,
                "operation_key": request.command.operation_key,
                "chat_view": view.model_dump(mode="json"),
            },
        )

    async def _apply_questions(
        self,
        action: OperatorAction,
        agent: UUID,
        generation: int,
        body: bytes,
        authorize: OwnerScopeCheck,
    ) -> JSONAnswer:
        query = (
            OperatorAgentTarget.model_validate_json(body)
            if action == "questions"
            else OperatorAnswerQuestions.model_validate_json(body)
        )
        if query.agent != agent:
            raise ValueError("operator questions target a different Agent")
        questions = self.questions
        if questions is None:
            return _json(404, {"error": "questions are unavailable"})
        _ = self.require_agent(agent)
        if isinstance(query, OperatorAnswerQuestions):
            answer = await asyncio.to_thread(
                questions.answer,
                agent,
                query.answers,
                OperationKey(query.operation_key),
                self.local_principal,
                authorize,
            )
            if isinstance(answer, ResolvedQuestions):
                if answer.inserted:
                    self._timeline_changed(agent, generation)
                return _json(
                    200,
                    {
                        "agent": str(agent),
                        "generation": generation,
                        "operation_key": query.operation_key,
                        "inbox_id": answer.inbox_id,
                    },
                )
            return _json(
                409,
                {
                    "code": "questions_changed",
                    "open": [item.model_dump(mode="json") for item in answer],
                },
            )
        open_questions = await asyncio.to_thread(questions.read, agent, authorize)
        return _json(200, {"open": [item.model_dump(mode="json") for item in open_questions]})

    async def _watch_timeline(
        self, request: OperatorScopedWatch, generation: int, authorize: OwnerScopeCheck
    ) -> JSONAnswer:
        agent = self.require_agent(request.agent)
        if self.watch is None:
            return _json(404, {"error": "live Chat watch is unavailable"})

        def check_authority() -> None:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize):
                pass

        await asyncio.to_thread(check_authority)
        try:
            page = await self.watch.wait(agent, generation, request.watch.cursor)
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
        generation: int | None = None,
        authorize: OwnerScopeCheck | None = None,
    ) -> JSONAnswer:
        agent = self.require_agent(message.agent)
        operation_key = OperationKey(message.operation_key)
        if (quote := message.quote) is not None:
            if authorize is None or generation is None:
                return _json(400, {"error": "A quote requires the current conversation scope"})
            prior = InboundRequest(
                agent,
                generation,
                self.local_principal,
                operation_key,
                "chat",
                message.content,
                owner_chat_payload(message.quote),
            )
            receipt = await asyncio.to_thread(
                self.writes.peer_inbound_receipt,
                prior,
                commit=False,
                authorize=authorize,
            )
            if receipt is not None:
                return _json(200, {**_receipt(receipt.receipt), "inserted": False})
            if not await valid_owner_quote(
                self.writes,
                self.local_principal,
                agent,
                generation,
                quote,
                authorize,
            ):
                return _json(
                    409, {"code": "quote_unavailable", "error": "The quoted message is unavailable"}
                )

        def commit() -> DeliveryResult:
            current = generation
            if current is None:
                _, placement, _ = self.writes.read_route_snapshot(agent)
                current = placement.generation
            request = InboundRequest(
                agent,
                current,
                self.local_principal,
                operation_key,
                "chat",
                message.content,
                owner_chat_payload(message.quote),
            )
            result = (
                self.writes.accept(request)
                if authorize is None
                else self.writes.peer_inbound_receipt(request, commit=True, authorize=authorize)
            )
            if result is None:
                raise NotCurrentOwnerError("operator send returned no committed receipt")
            return result

        result = await asyncio.to_thread(commit)
        if result.inserted:
            self._timeline_changed(agent, result.receipt.generation)
        return _json(200, {**_receipt(result.receipt), "inserted": result.inserted})

    def _timeline_changed(self, agent: UUID, generation: int) -> None:
        if self.watch is not None:
            self.watch.publish(agent, generation, TimelineHead())

    async def read_turn(self, body: bytes) -> JSONAnswer:
        query = OperatorReadTurn.model_validate_json(body)
        agent = self.require_agent(query.agent)
        turn = await asyncio.to_thread(self.turns.read, agent, query.inbox_id)
        if turn is None:
            return _json(404, {"error": "turn not yet claimed"})
        response = await render_turn(self.turns, agent, turn)
        status = 503 if response.get("reply_unavailable") else 200
        return _json(status, response)

    async def reconcile_turn(self, body: bytes) -> JSONAnswer:
        query = OperatorReconcileTurn.model_validate_json(body)
        agent = self.require_agent(query.agent)
        prove = self.prove_reconciliation
        if prove is None or self.agents[agent] not in (Harness.CODEX, Harness.CLAUDE_CODE):
            return _json(409, {"error": "no recovery verifier for this harness"})
        response = await asyncio.to_thread(self._reconcile_turn, query, agent, prove)
        if response[0] == 200 and not query.dry_run and self.watch is not None:
            self.watch.publish(agent, query.generation, TimelineHead())
        return response

    def _reconcile_turn(
        self,
        query: OperatorReconcileTurn,
        agent: UUID,
        prove: Callable[[UUID, str, str | None, str], OwnerTurnResult],
    ) -> JSONAnswer:
        turn = self.turns.read(agent, query.inbox_id)
        if turn is None:
            raise OwnerTurnNotFoundError("turn has not been claimed")
        if turn.generation != query.generation:
            raise OwnerTurnGenerationMismatchError("turn placement generation has changed")
        if turn.status is not OwnerTurnStatus.RECONCILIATION_REQUIRED:
            return _json(409, {"error": "turn is not awaiting reconciliation"})
        try:
            result = prove(agent, query.session_id, query.provider_turn_id, turn.inbox_operation_id)
        except (OSError, RuntimeError) as error:
            _log.warning(
                "Native record reconciliation could not prove the turn: %s", type(error).__name__
            )
            return _json(409, {"error": "provider record could not prove completion"})
        if result.harness != self.agents[agent].value:
            return _json(409, {"error": "provider record belongs to another harness"})
        if not query.dry_run:
            try:
                turn = self.turns.reconcile(agent, query.inbox_id, proven_outcome=result)
            except LookupError:
                return _json(409, {"error": "turn changed during reconciliation"})
        return _json(
            200,
            {
                "inbox_id": str(turn.inbox_id),
                "status": turn.status.value,
                "proven_outcome": OwnerTurnStatus.COMPLETED.value,
                "session_id": result.session_id,
                "provider_turn_id": result.provider_turn_id,
                "would_publish_reply": result.reply_ref is not None,
                "dry_run": query.dry_run,
            },
        )

    async def cancel_turn(self, body: bytes) -> JSONAnswer:
        return self._commit_cancel(OperatorCancelTurn.model_validate_json(body))

    def _commit_cancel(
        self, query: OperatorCancelTurn, *, authorize: OwnerScopeCheck | None = None
    ) -> JSONAnswer:
        agent = self.require_agent(query.agent)
        record = self.turns.request_cancel(
            agent, int(query.inbox_id), generation=query.generation, authorize=authorize
        )
        return _json(
            200,
            {
                "agent": str(agent),
                "inbox_id_decimal": str(record.inbox_id),
                "generation": record.generation,
                "status": record.status.value,
                "cancel_requested": record.cancel_requested,
            },
        )

    async def read_roster(self, body: bytes) -> JSONAnswer:
        _ = StrictJSON.model_validate_json(body)

        def snapshot() -> dict[str, object]:
            agents: list[dict[str, object]] = []
            archived: list[str] = []
            candidates = sorted(self.agents.keys() | self.history_receipts.keys())
            for placement in self.writes.read_roster_placements(candidates):
                agent = placement.agent
                harness = self.agents.get(agent)
                if harness is None:
                    archived.append(str(agent))
                else:
                    alias = None if self.aliases is None else self.aliases.by_agent.get(agent)
                    birth = self.managed_births.get(agent)
                    if birth is not None:
                        if not birth.display_to_user:
                            continue
                        alias = birth.alias
                    agents.append(
                        {
                            "agent": str(agent),
                            "generation": placement.generation,
                            "harness": harness.value,
                            "node": placement.owner_node,
                            **({"alias": alias} if alias is not None else {}),
                        }
                    )
            return {"agents": agents, **({"archived_agents": archived} if archived else {})}

        return _json(200, await asyncio.to_thread(snapshot))

    async def resolve_alias(self, body: bytes) -> JSONAnswer:
        query = OperatorResolveAlias.model_validate_json(body)
        agent = None if self.aliases is None else self.aliases.by_alias.get(query.alias)
        if agent is None and self.lookup_number is not None:
            agent = await asyncio.to_thread(self.lookup_number, query.alias)
        if agent is None or (
            agent in self.managed_births and not self.managed_births[agent].display_to_user
        ):
            return _json(404, {"error": "Agent number is unavailable in the operator roster"})
        return _json(200, {"agent": str(agent)})

    async def read_timeline(self, body: bytes) -> JSONAnswer:
        return await self._query_timeline(OperatorTimelinePage.model_validate_json(body))

    async def _query_timeline(
        self, query: OperatorTimelinePage, *, authorize: OwnerScopeCheck | None = None
    ) -> JSONAnswer:
        agent = self.require_agent(query.agent)
        if query.before_prior_id is not None:
            self._verify_prior_request(query, authorize)
            if query.before_prior_id != "latest":
                prior = await self._prior_window(agent, query, authorize)
                return _json(200, {"entries": [], "next_before_id": None, **prior})
        return await self._live_timeline(agent, query, authorize)

    async def _live_timeline(
        self, agent: UUID, query: OperatorTimelinePage, authorize: OwnerScopeCheck | None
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
            current_generation_only=authorize is not None and query.scope_generation is not None,
        )
        entries = [
            await render_timeline_entry(self.turns, agent, item, self.local_principal, authorize)
            for item in page[: query.limit]
        ]
        next_id = page[query.limit - 1].fact.receipt.inbox_id if len(page) > query.limit else None
        cursor = "next_before_id" if descending else "next_after_id"
        prior = await self._prior_page(agent, query, next_id, authorize)
        payload: dict[str, object] = {"entries": entries, cursor: next_id, **prior}
        if query.before_prior_id == "latest" and query.before_id is None:
            payload["server_now"] = self.turns.now().astimezone(UTC).isoformat()
        return _json(200, payload)

    async def _prior_page(
        self,
        agent: UUID,
        query: OperatorTimelinePage,
        next_id: int | None,
        authorize: OwnerScopeCheck | None,
    ) -> dict[str, object]:
        earliest = next_id is None if query.order == "desc" else query.after_id == 0
        if not earliest or authorize is None or query.scope_generation is None:
            return {}
        if query.before_prior_id is not None:
            return dict(await self._prior_window(agent, query, authorize))
        messages = await asyncio.to_thread(
            self._read_prior, agent, query.scope_generation, authorize
        )
        return {"prior_messages": messages} if messages else {}

    @staticmethod
    def _verify_prior_request(
        query: OperatorTimelinePage, authorize: OwnerScopeCheck | None
    ) -> None:
        if query.order != "desc" or query.scope_generation is None or authorize is None:
            raise ValueError("prior message pages require a descending scoped timeline")
        if query.before_prior_id != "latest" and (
            query.before_id is not None or "after_id" in query.model_fields_set
        ):
            raise ValueError("prior and live cursors must be separate")

    async def _prior_window(
        self, agent: UUID, query: OperatorTimelinePage, authorize: OwnerScopeCheck | None
    ) -> PriorChatPage:
        generation, cursor = query.scope_generation, query.before_prior_id
        if generation is None or cursor is None or authorize is None:
            raise ValueError("prior message page requires an authorized cursor scope")
        return await asyncio.to_thread(
            self._read_prior_window, agent, generation, authorize, cursor
        )

    def _read_prior_window(
        self, agent: UUID, generation: int, authorize: OwnerScopeCheck, cursor: str
    ) -> PriorChatPage:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            if state.placement.generation != generation:
                raise OwnerTurnGenerationMismatchError("prior conversation placement changed")
            try:
                return read_prior_chat_page(conn, agent, generation, cursor)
            except SQLiteError as error:
                raise PriorChatPageUnavailableError(
                    "Prior message storage is unavailable"
                ) from error

    def _read_prior(
        self, agent: UUID, generation: int, authorize: OwnerScopeCheck
    ) -> list[dict[str, str]]:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            if state.placement.generation != generation:
                raise OwnerTurnGenerationMismatchError("prior conversation placement changed")
            try:
                return read_prior_chat(conn, agent, generation)
            except (ValueError, SQLiteError) as error:
                _log.warning("Operator prior conversation unavailable: %s", type(error).__name__)
                return []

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

    async def read_background(self, body: bytes) -> JSONAnswer:
        query = OperatorTimelineTail.model_validate_json(body)
        agent = self.require_agent(query.agent)
        if self.agy_background is None or self.agents[agent] is not Harness.ANTIGRAVITY:
            return _json(200, {"entries": [], "next_after_id": None, "unconfirmed": 0})
        try:
            unconfirmed, page = await asyncio.to_thread(
                self.agy_background.read_page, agent, after_id=query.after_id, limit=query.limit + 1
            )
        except (OSError, RuntimeError) as error:
            _log.warning("Antigravity background evidence is unavailable: %s", type(error).__name__)
            return _json(503, {"error": "background evidence is unavailable"})
        entries = [
            {"publication_id": str(pid), "cause": evidence.cause, "reply": text}
            for pid, evidence, text in page[: query.limit]
        ]
        marker = page[query.limit - 1][0] if len(page) > query.limit else None
        return _json(200, {"entries": entries, "next_after_id": marker, "unconfirmed": unconfirmed})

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
    if relay is None:
        return {
            **routes.build(delivery),
            ("POST", "/owner-local/operator-scoped"): routes.refuse_scoped_operator,
        }
    return {
        **routes.build(delivery, operator=relay.forward, operator_roster=relay.live_roster),
        ("POST", "/owner-local/operator-scoped"): relay.scoped,
    }


def operator_worker_identities(
    config: NodeConfig,
    writes: OwnerLocalWrites,
    aliases: LegacyAgentAliases | None,
    roster: Mapping[UUID, Harness],
    *,
    euid: int,
) -> dict[UUID, WorkerIdentity]:
    workers: dict[UUID, WorkerIdentity] = {}
    for entry in config.agents:
        if entry.agent not in roster:
            continue
        if entry.managed_birth is not None:
            worker = managed_worker(entry.managed_birth, entry.model)
        elif aliases is not None:
            facts = entry.directory_facts
            alias = aliases.by_agent.get(entry.agent)
            if (
                facts is None
                and alias is not None
                and entry.directory_source_sha256 is not None
                and entry.migration_receipt_sha256 is not None
            ):
                with writes.local_history_snapshot(entry.agent) as (conn, directory, chain):
                    facts = read_verified_directory_facts(
                        conn,
                        directory,
                        entry.agent,
                        chain,
                        entry.migration_receipt_sha256,
                        entry.directory_source_sha256,
                        alias=alias,
                        euid=euid,
                        directory_only=False,
                    )
            worker = None if facts is None else directory_worker(entry, facts, aliases)
        else:
            worker = None
        if worker is not None:
            workers[entry.agent] = worker
    return workers
