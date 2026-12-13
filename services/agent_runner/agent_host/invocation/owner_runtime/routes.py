import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from pydantic import Field, ValidationError

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    DeliveryReceipt,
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
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq, Seq
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias, LegacyAgentAliases
from base.daemon.health import RouteHandler
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.external.owner_agy_background import (
    OwnerAgyBackground,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import (
    OwnerTurnExecutor,
    OwnerTurnGenerationMismatchError,
    OwnerTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerTurnRecord

from .config import InboxID, StrictJSON
from .history import HistoryEvidenceUnavailableError, read_history

_log = logging.getLogger(__name__)
type JSONAnswer = tuple[int, bytes, str]
type RouteMap = dict[tuple[str, str], RouteHandler]


class _Submit(StrictJSON):
    agent: UUID
    operation_key: str
    content: str


class _ReadTurn(StrictJSON):
    agent: UUID
    inbox_id: InboxID


class _ResolveAlias(StrictJSON):
    alias: LegacyAgentAlias


class _CancelTurn(StrictJSON):
    agent: UUID
    inbox_id: ConfirmedSeq
    generation: Annotated[int, Field(ge=0, le=MAX_SEQ)]


class _Timeline(StrictJSON):
    agent: UUID
    after_id: Annotated[int, Field(ge=0, le=MAX_SEQ)] = 0
    limit: Annotated[int, Field(ge=1, le=64)] = 32


class _History(StrictJSON):
    agent: UUID
    after_id: Seq = "0"
    limit: Annotated[int, Field(ge=1, le=64)] = 32


class _Send(_Submit):
    source: UUID


def _json(status: int, response: dict[str, object]) -> JSONAnswer:
    return status, json.dumps(response).encode(), "application/json"


def _receipt(receipt: DeliveryReceipt) -> dict[str, object]:
    return {
        "agent": str(receipt.agent),
        "generation": receipt.generation,
        "operation_key": receipt.operation_key.value,
        "digest": receipt.digest,
        "inbox_id": receipt.inbox_id,
        "inbox_operation_id": receipt.inbox_operation_id,
    }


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

    def build(self, delivery: AgentMessageDelivery | None) -> RouteMap:
        routes = {
            ("POST", "/owner-local/inbox"): _errors(self.submit),
            ("POST", "/owner-local/turns"): _errors(self.read_turn),
            ("POST", "/owner-local/cancel"): _errors(self.cancel_turn),
            ("POST", "/owner-local/roster"): _errors(self.read_roster),
            ("POST", "/owner-local/timeline"): _errors(self.read_timeline),
            ("POST", "/owner-local/history"): _errors(self.read_history),
            ("POST", "/owner-local/background"): _errors(self.read_background),
            ("POST", "/owner-local/resolve-alias"): _errors(self.resolve_alias),
        }
        if delivery is not None:

            async def send(body: bytes) -> JSONAnswer:
                return await self.send(body, delivery)

            routes["POST", "/owner-local/send"] = _errors(send)
        return routes

    def require_agent(self, raw: UUID) -> UUID:
        agent = parse_agent_uuid(raw)
        if agent not in self.agents:
            raise PrincipalNotAuthorizedError(str(agent))
        return agent

    async def submit(self, body: bytes) -> JSONAnswer:
        message = _Submit.model_validate_json(body)
        agent = self.require_agent(message.agent)
        operation_key = OperationKey(message.operation_key)

        def commit() -> dict[str, object]:
            _, placement, _ = self.writes.read_route_snapshot(agent)
            result = self.writes.accept(
                InboundRequest(
                    agent,
                    placement.generation,
                    self.local_principal,
                    operation_key,
                    "chat",
                    message.content,
                )
            )
            return {**_receipt(result.receipt), "inserted": result.inserted}

        return _json(200, await asyncio.to_thread(commit))

    async def read_turn(self, body: bytes) -> JSONAnswer:
        query = _ReadTurn.model_validate_json(body)
        agent = self.require_agent(query.agent)
        turn = await asyncio.to_thread(self.turns.read, agent, query.inbox_id)
        if turn is None:
            return _json(404, {"error": "turn not yet claimed"})
        response = await self._render_turn(agent, turn)
        status = 503 if response.get("reply_unavailable") else 200
        return _json(status, response)

    async def cancel_turn(self, body: bytes) -> JSONAnswer:
        query = _CancelTurn.model_validate_json(body)
        agent = self.require_agent(query.agent)
        record = self.turns.request_cancel(agent, int(query.inbox_id), generation=query.generation)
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
            for agent in sorted(self.agents.keys() | self.history_receipts.keys()):
                _, placement, _ = self.writes.read_route_snapshot(agent)
                if placement.owner_node != self.writes.node.local_node:
                    continue
                harness = self.agents.get(agent)
                if harness is None:
                    archived.append(str(agent))
                else:
                    alias = None if self.aliases is None else self.aliases.by_agent.get(agent)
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
        query = _ResolveAlias.model_validate_json(body)
        agent = None if self.aliases is None else self.aliases.by_alias.get(query.alias)
        if agent is None:
            return _json(404, {"error": "legacy Agent number is unknown"})
        return _json(200, {"agent": str(agent)})

    async def read_timeline(self, body: bytes) -> JSONAnswer:
        query = _Timeline.model_validate_json(body)
        agent = self.require_agent(query.agent)
        page = await asyncio.to_thread(
            self.turns.read_page, agent, after_id=query.after_id, limit=query.limit + 1
        )
        entries: list[dict[str, object]] = []
        for turn, fact in page[: query.limit]:
            details = (
                {
                    "inbox_id": fact.receipt.inbox_id,
                    "generation": fact.receipt.generation,
                    "status": "received",
                    "result": None,
                    "publication_id": None,
                    "failure_reason": None,
                    "reply": None,
                }
                if turn is None
                else await self._render_turn(agent, turn)
            )
            entries.append({**details, "input": fact.content, "kind": fact.kind})
        next_id = page[query.limit - 1][1].receipt.inbox_id if len(page) > query.limit else None
        return _json(200, {"entries": entries, "next_after_id": next_id})

    async def read_history(self, body: bytes) -> JSONAnswer:
        query = _History.model_validate_json(body)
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
        query = _Timeline.model_validate_json(body)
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

    async def _render_turn(self, agent: UUID, turn: OwnerTurnRecord) -> dict[str, object]:
        response: dict[str, object] = {
            "inbox_id": turn.inbox_id,
            "inbox_id_decimal": str(turn.inbox_id),
            "cancel_requested": turn.cancel_requested,
            "generation": turn.generation,
            "status": turn.status.value,
            "result": None if turn.result is None else turn.result.model_dump(mode="json"),
            "publication_id": turn.publication_id,
            "failure_reason": turn.failure_reason,
        }
        if turn.result is None or turn.result.reply_ref is None:
            return {**response, "reply": None}
        try:
            reply = await self.turns.read_reply(agent, turn.inbox_id)
        except (LookupError, ValueError, OSError, RuntimeError) as exc:
            _log.warning(
                "Owner reply evidence unavailable for agent %s: %s", agent, type(exc).__name__
            )
            return {**response, "reply": None, "reply_unavailable": True}
        return {**response, "reply": reply}

    async def send(self, body: bytes, delivery: AgentMessageDelivery) -> JSONAnswer:
        message = _Send.model_validate_json(body)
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
