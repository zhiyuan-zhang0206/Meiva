# meiva:note
# The operator HTTP route callbacks of `LocalRoutes`: each callback implements the effect behind
# one operator binding row of the capability table. The table owns the strict contract, action,
# route placement and principal rule; `LocalRoutes` supplies the host state through this mixin.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel

from base.agents.inbox.host_write import OperationKey, OriginPrincipal
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.to_user.host_links import LinkedFilePolicy
from base.api_contracts.agent_contract import Harness
from base.api_contracts.web.attention import AttentionFocusIn
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from services.agent_runner.agent_host.invocation.external.host_commands import HostCommands
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from ...capabilities.operator.capability import FilesAction, operator_payload
from ...capabilities.operator.contracts import (
    AgentSend,
    JSONAnswer,
    OperatorActivityQuery,
    OperatorAgentTarget,
    OperatorAnswerQuestions,
    OperatorCommandsQuery,
    OperatorHistory,
    OperatorScopedWatch,
    OperatorSubmit,
    OperatorTimelinePage,
    operator_json,
)
from ...history import read_history
from ...peer.chat_view import ChatViewSubmission
from ...peer.live_chat import LiveChatWatch
from ..file_routes import OperatorFiles
from ..questions import HostQuestions, ResolvedQuestions
from ..steps import HostSteps
from ..usage_ledger import ActivityReader

_json = operator_json


class OperatorRouteActions:
    writes: HostLocalWrites
    local_principal: OriginPrincipal
    usage_activity: ActivityReader | None
    inactive_agents: frozenset[UUID]
    questions: HostQuestions | None
    steps: HostSteps | None
    commands: HostCommands | None
    agents: Mapping[UUID, Harness]
    aliases: LegacyAgentAliases | None
    workspaces: Mapping[UUID, Path]
    linked_files: LinkedFilePolicy | None
    turns: HostTurnExecutor
    watch: LiveChatWatch | None
    attention_focus: Callable[[AttentionFocusIn], Awaitable[JSONAnswer]] | None

    def require_agent(self, raw: UUID) -> UUID: ...
    def _timeline_changed(self, agent: UUID) -> None: ...
    async def _query_timeline(
        self, query: OperatorTimelinePage, *, authorize: HostScopeCheck | None = None
    ) -> JSONAnswer: ...
    async def _watch_timeline(
        self, request: OperatorScopedWatch, authorize: HostScopeCheck
    ) -> JSONAnswer: ...
    async def _commit_message(
        self, message: OperatorSubmit, *, authorize: HostScopeCheck | None = None
    ) -> JSONAnswer: ...
    def _write_chat_view(
        self, request: ChatViewSubmission, authorize: HostScopeCheck
    ) -> JSONAnswer: ...

    async def _operator_timeline(
        self, request: OperatorTimelinePage, authorize: HostScopeCheck | None
    ) -> JSONAnswer:
        return await self._query_timeline(request, authorize=authorize)

    async def _operator_watch_timeline(
        self, request: OperatorScopedWatch, authorize: HostScopeCheck
    ) -> JSONAnswer:
        return await self._watch_timeline(request, authorize)

    async def _operator_send_message(
        self, request: OperatorSubmit, authorize: HostScopeCheck | None
    ) -> JSONAnswer:
        return await self._commit_message(request, authorize=authorize)

    async def _operator_activity(
        self, query: OperatorActivityQuery, authorize: HostScopeCheck | None
    ) -> JSONAnswer:
        agent = self.require_agent(query.agent)
        if self.usage_activity is None:
            return _json(404, {"error": "agent activity usage is unavailable"})
        hours = None if query.hours is None else int(query.hours)
        return _json(200, await asyncio.to_thread(self.usage_activity, agent, hours, authorize))

    async def _operator_history(self, query: OperatorHistory) -> JSONAnswer:
        agent = parse_agent_uuid(query.agent)
        if agent not in self.inactive_agents:
            _ = self.require_agent(agent)
        rows = await asyncio.to_thread(
            read_history,
            self.writes,
            agent,
            after_id=int(query.after_id),
            limit=query.limit + 1,
        )
        entries = rows[: query.limit]
        next_id = entries[-1]["publication_id"] if len(rows) > query.limit else None
        return _json(200, {"entries": entries, "next_after_id": next_id})

    async def _operator_questions(
        self,
        _action: str,
        query: OperatorAgentTarget | OperatorAnswerQuestions,
        agent: UUID,
        authorize: HostScopeCheck,
    ) -> JSONAnswer:
        if self.questions is None:
            return _json(404, {"error": "questions are unavailable"})
        _ = self.require_agent(agent)
        if isinstance(query, OperatorAnswerQuestions):
            answer = await asyncio.to_thread(
                self.questions.answer,
                agent,
                query.answers,
                OperationKey(query.operation_key),
                self.local_principal,
                authorize,
            )
            if isinstance(answer, ResolvedQuestions):
                if answer.inserted:
                    self._timeline_changed(agent)
                return _json(
                    200,
                    {
                        "agent": str(agent),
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
        open_questions = await asyncio.to_thread(self.questions.read, agent, authorize)
        return _json(200, {"open": [item.model_dump(mode="json") for item in open_questions]})

    async def _operator_steps(
        self, _query: OperatorAgentTarget, agent: UUID, authorize: HostScopeCheck
    ) -> JSONAnswer:
        if self.steps is None:
            return _json(404, {"error": "steps are unavailable"})
        _ = self.require_agent(agent)
        snapshot = await asyncio.to_thread(self.steps.read, agent, authorize)
        return _json(200, snapshot.model_dump(mode="json"))

    async def _operator_commands(
        self, _query: OperatorCommandsQuery, agent: UUID | None
    ) -> JSONAnswer:
        if agent is None:
            if self.commands is None:
                return _json(200, {"commands": []})
            return await asyncio.to_thread(self.commands.response)
        _ = self.require_agent(agent)
        if self.commands is None:
            return _json(200, {"commands": []})
        return await asyncio.to_thread(self.commands.agent_response, harness=self.agents[agent])

    async def _operator_files(
        self, action: FilesAction, query: BaseModel, agent: UUID, authorize: HostScopeCheck
    ) -> JSONAnswer:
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
        return await files.respond(action, operator_payload(query))

    async def _operator_write_view(
        self, _action: str, request: ChatViewSubmission, agent: UUID, authorize: HostScopeCheck
    ) -> JSONAnswer:
        _ = agent
        return await asyncio.to_thread(self._write_chat_view, request, authorize)

    async def _operator_local_send(self, _request: AgentSend) -> JSONAnswer:
        raise RuntimeError("Operator local send requires an Agent message delivery")

    async def _call_attention_focus(self, request: AttentionFocusIn) -> JSONAnswer:
        focus = self.attention_focus
        if focus is None:
            raise RuntimeError("Operator attention focus is not configured on this host")
        return await focus(request)
