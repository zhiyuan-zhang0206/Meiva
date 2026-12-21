"""Host-side create-agent options probing and top-level user Agent creation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from base.api_contracts.host.create_agent import (
    CreateAgentMachineOptions,
    CreateAgentMachineRow,
    CreateAgentOptionsSnapshot,
    CreateAgentResult,
    CreateAgentSubmission,
)
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError
from meiva_meta_harness.host.net.read_snapshot import PeerRead

from ..birth import ManagedBirthService
from ..capabilities.user.contracts import JSONAnswer, user_json
from ..provider_settings import HarnessRestartCatalogue


@dataclass(frozen=True, slots=True)
class HostCreateAgentService:
    node: str
    known_hosts: frozenset[str]
    catalogue: HarnessRestartCatalogue
    birth_service: ManagedBirthService | None
    pull_peers: Callable[[frozenset[str]], Awaitable[PeerRead[CreateAgentMachineOptions]]]
    create_remote: Callable[[str, CreateAgentSubmission], Awaitable[CreateAgentResult]] | None

    async def local_options(self) -> CreateAgentMachineOptions:
        harnesses = await self.catalogue.inspect_all(birth_enabled=self.birth_service is not None)
        return CreateAgentMachineOptions(node=self.node, state="responding", harnesses=harnesses)

    async def create_local(self, submission: CreateAgentSubmission) -> CreateAgentResult:
        if self.birth_service is None:
            raise RuntimeError("Agent creation is not enabled on this host")
        canonical_model, effort = await self.catalogue.validate_creation(
            submission.harness, submission.model, submission.reasoning_effort
        )
        cleaned_label = submission.label.strip() or None
        entry, alias = await self.birth_service.create_user_agent(
            harness=submission.harness,
            model=canonical_model,
            reasoning_effort=effort,
            label=cleaned_label,
        )
        facts = entry.managed_birth
        return CreateAgentResult(
            agent=entry.agent,
            alias=alias,
            node=self.node,
            harness=entry.harness,
            model=entry.model or canonical_model,
            reasoning_effort=entry.reasoning_effort,
            label=None if facts is None else facts.label,
        )

    async def list_options(self) -> JSONAnswer:
        local = await self.local_options()
        peer_nodes = self.known_hosts - {self.node}
        peer_read: PeerRead[CreateAgentMachineOptions] = (
            PeerRead({}, ()) if not peer_nodes else await self.pull_peers(peer_nodes)
        )
        machines: list[CreateAgentMachineRow] = [
            CreateAgentMachineRow(
                node=local.node,
                local=True,
                state=local.state,
                harnesses=local.harnesses,
                error=local.error,
            )
        ]
        for node in sorted(peer_nodes):
            reply = peer_read.replies.get(node)
            if reply is None:
                machines.append(
                    CreateAgentMachineRow(
                        node=node,
                        local=False,
                        state="unavailable",
                        harnesses=(),
                        error="Host is unreachable",
                    )
                )
            else:
                machines.append(
                    CreateAgentMachineRow(
                        node=reply.node,
                        local=False,
                        state=reply.state,
                        harnesses=reply.harnesses,
                        error=reply.error,
                    )
                )
        snapshot = CreateAgentOptionsSnapshot(
            machines=tuple(machines),
            unavailable_hosts=peer_read.unavailable_hosts,
        )
        return user_json(200, snapshot.model_dump(mode="json"))

    async def create(self, submission: CreateAgentSubmission) -> JSONAnswer:
        target = submission.machine.strip()
        if target not in (self.known_hosts | {self.node}):
            return user_json(400, {"error": f"Unknown machine: {target}"})
        try:
            if target == self.node:
                result = await self.create_local(submission)
            elif self.create_remote is None:
                return user_json(503, {"error": f"Remote host {target} is unreachable"})
            else:
                result = await self.create_remote(target, submission)
        except PeerHTTPStatusError as exc:
            status = exc.status if exc.status in {400, 409, 422, 503} else 503
            return user_json(status, {"error": str(exc) or "Agent creation failed"})
        except ValueError as exc:
            return user_json(400, {"error": str(exc)})
        except (OSError, RuntimeError) as exc:
            return user_json(503, {"error": str(exc) or "Agent creation is unavailable"})
        return user_json(201, result.model_dump(mode="json"))
