from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery, parse_inbox_delivery
from base.api_contracts.host.agents.agent_roster import DEFAULT_DIRECTORY_LIMIT
from base.api_contracts.host.agents.agent_roster import AgentDirectoryRow as AgentRow
from base.api_contracts.host.capabilities.agent.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.directory import (
    ReadAgentDirectory,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import SpawnAgent
from base.api_contracts.host.transport.web.submissions import REQUIRED_LABEL_ADAPTER
from base.host.boundary.arguments import coerce_str, coerce_typed
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.validation import peer_target
from meiva.sdk_surface.operations.attachments import attachment_transport

__all_for_meiva__ = [
    "AgentDirectoryPage",
    "AgentRow",
    "SpawnedAgent",
    "get_last_message",
    "get_status",
    "interrupt",
    "list_agents",
    "send_message",
    "spawn",
]


@dataclass
class SpawnedAgent:
    """The agent `spawn` started.

    `uuid` is its identity. `alias` is the small number people use to name it, or None when it has
    none yet: a hidden agent gets one only with `meiva.self.claim_alias()`, and a shown one once
    every machine of the fleet answers.
    """

    uuid: UUID
    alias: int | None


@dataclass
class AgentDirectoryPage:
    """One page of peers. Pass next_cursor as cursor to continue."""

    agents: list[AgentRow]
    next_cursor: str | None
    unavailable_hosts: tuple[str, ...]


def list_agents(
    *,
    display_to_user: bool | None = None,
    query: str = "",
    cursor: str | None = None,
    limit: int = DEFAULT_DIRECTORY_LIMIT,
) -> AgentDirectoryPage:
    """Read one page of agents, most recently active first.

    `display_to_user=True` selects agents the user sees, `False` selects hidden
    agents, and `None` includes both. Search by label substring or exact alias or UUID with
    `query` (at most 200 characters). The page holds at most
    `limit` agents (1 through 200). Continue with `next_cursor` as `cursor`,
    retaining the same visibility filter and query; the cursor is opaque. An agent
    that is active between two pages moves ahead of the cursor, so later pages do
    not list it.
    """
    request = ReadAgentDirectory(
        display_to_user=coerce_typed(display_to_user, "display_to_user", bool, allow_none=True),
        query=coerce_str(query, "query"),
        cursor=coerce_typed(cursor, "cursor", str, allow_none=True),
        limit=coerce_typed(limit, "limit", int),
    )
    client = attachment_transport.require_host_client("meiva.agents.list_agents")
    directory = client.read_agents(request)
    return AgentDirectoryPage(
        agents=list(directory.agents),
        next_cursor=directory.next_cursor,
        unavailable_hosts=directory.unavailable_hosts,
    )


def spawn(
    prompt: str | None = None,
    machine: str | None = None,
    config_overlay: dict[str, object] | None = None,
    *,
    label: str | None = None,
    display_to_user: bool = False,
    fork_from: int | UUID | str | None = None,
) -> SpawnedAgent:
    """Start a new agent (or fork an existing agent); does not block.

    The machine that runs you creates the agent from your approved child profile.
    A creation is not keyed: retrying after an uncertain response can create a
    second agent, which the user removes.

    `prompt` is the first message — make it self-contained; omit it to leave the agent idling.
    Returns the new agent as `SpawnedAgent(uuid, alias)`; `alias` is None until it has one.

    For a fresh spawn, `label` is required and must be a non-empty, printable name (up to 256
    characters), `machine` defaults to yours, and `config_overlay` must supply `llm_model` and
    may supply `reasoning_effort` and `harness` ("meiva", "claude_code", "codex" or "antigravity",
    default the parent's); any other key is refused. Choose the model under shared memory's
    `meiva/rulings/model/model-and-provider-policy.md`.

    When `fork_from` names an agent (numeric alias or UUID), the new agent is forked on
    that source agent's own machine and harness with an independent session inheriting the source
    conversation context: `machine`, `label`, and `config_overlay` are optional (omitted values
    inherit from the source; specifying a different `machine` or `harness` fails fast). If the
    source is idle, the fork runs immediately; if running, it is scheduled for the next idle turn
    boundary before any waiting runtime change or next input claim.
    `display_to_user` controls whether the new agent appears in the user's sidebar (default False).
    """
    return spawn_impl(
        prompt=prompt,
        machine=machine,
        config=config_overlay,
        label=label,
        display_to_user=display_to_user,
        fork_from=fork_from,
    )


def spawn_impl(
    *,
    prompt: str | None,
    machine: str | None,
    config: dict[str, object] | None,
    label: str | None,
    display_to_user: bool,
    fork_from: int | UUID | str | None = None,
) -> SpawnedAgent:
    prompt = coerce_str(prompt, "prompt", allow_none=True)
    machine = coerce_str(machine, "machine", allow_none=True)
    config = coerce_typed(config, "config", dict, allow_none=True)
    fork_target = None if fork_from is None else peer_target(fork_from, "fork_from")
    if fork_target is None or label is not None:
        validated_label: str | None = REQUIRED_LABEL_ADAPTER.validate_python(
            coerce_str(label, "label")
        )
    else:
        validated_label = None
    display_to_user = coerce_typed(display_to_user, "display_to_user", bool)
    from meiva.agents.overlay_columns import require_spawn_model, split_overlay_columns

    harness, fields = split_overlay_columns(config)
    client = attachment_transport.require_host_client("meiva.agents.spawn")
    if fields.keys() - {"llm_model", "reasoning_effort"}:
        raise ValueError("Node creation requires a fresh Agent and its approved child profile")
    model: str | None = (
        require_spawn_model(fields) if fork_target is None or "llm_model" in fields else None
    )
    effort = fields.get("reasoning_effort")
    if effort is not None and not isinstance(effort, str):
        raise ValueError("Node child reasoning effort must be a string")
    accepted = client.spawn(
        SpawnAgent(
            prompt=prompt,
            label=validated_label,
            harness=harness,
            model=model,
            reasoning_effort=effort,
            machine=machine,
            display_to_user=display_to_user,
            fork_from=fork_target,
        )
    )
    return SpawnedAgent(uuid=accepted.agent, alias=accepted.alias)


def interrupt(
    agent_id: int | UUID | str, message: str, *, operation_key: str | None = None
) -> bool:
    """Interrupt the agent's running turn and tell it why; the agent stays alive.

    `message` is mandatory and non-blank. The agent is first told its turn was
    interrupted by you, then receives `message` as a chat from you, so the first
    thing it reads afterwards is your reason. The message is queued before the
    interruption and is delivered either way, whether a turn was running or not.
    Returns True if a running turn was interrupted, or False if the agent was
    already idling and did not need interruption. Background work and shell
    sessions continue independently. On a Node, retain the same operation key
    to confirm a result after an uncertain response."""
    target = peer_target(agent_id, "agent_id")
    message = coerce_str(message, "message")
    if not message.strip():
        raise ValueError("message must not be blank")
    operation_key = coerce_str(operation_key, "operation_key", allow_none=True)
    client = attachment_transport.require_host_client("meiva.agents.interrupt")
    if operation_key is None and process_context.in_exec_turn():
        operation_key = process_context.current_context().sdk_operation_uid()
    return client.interrupt(target, message, operation_key=operation_key)


def send_message(
    agent_id: int | UUID | str,
    content: str,
    *,
    operation_key: str | None = None,
    delivery: Literal["steer", "queue"] | None = None,
) -> None:
    """Send a message to a peer and wake it if idle.

    A Node turn uses a UUID or an alias. The call returns once
    the message is in the peer's inbox, which is before the peer reads it. It
    raises, with the reason, when the peer does not exist or its machine cannot
    be reached; nothing is sent later. When the error says the message may have
    been delivered, send it again with the same operation_key, which is safe.
    When omitted, the runtime supplies a key. A registered schedule process passes no key.
    Every message is appended to the peer's pending queue in arrival order.
    `delivery` is "steer" (the default) to also ask a running turn to flush
    all pending messages together at its next tool-call boundary, or "queue"
    to only enqueue for the next steer or turn end; an idle peer starts a
    turn with its pending queue either way. A registered schedule refuses
    `delivery`.
    """
    content = coerce_str(content, "content", allow_types=(list,))
    raw_delivery = coerce_str(delivery, "delivery", allow_none=True)
    choice: InboxDelivery | None = (
        None if raw_delivery is None else parse_inbox_delivery(raw_delivery)
    )
    fresh_key = str(uuid4())
    if attachment_transport.send_schedule_message(
        agent_id, content, operation_key=operation_key, delivery=choice, fresh_key=fresh_key
    ):
        return
    client = attachment_transport.require_host_client("meiva.agents.send_message")
    context = process_context.bound_context()
    key = (
        context.sdk_operation_uid()
        if operation_key is None and context is not None
        else operation_key
    )
    target = peer_target(agent_id, "agent_id")
    client.send(target, content, operation_key=fresh_key if key is None else key, delivery=choice)


def get_last_message(agent_id: int | UUID | str) -> AgentMessageRow:
    """Return the agent's identity and its most recent AI turn text, if any.

    The text is the agent's latest output, not necessarily addressed to you:
    it may be text sent to another agent or an update for the user, and it is
    not a message inbox. To check whether the agent sent you a message, look
    at the messages you received, not this text. While the agent is working it
    can be a half-finished preamble that ends mid-sentence (often with a
    trailing colon), not a conclusion. A Node reads the latest verified committed
    reply, falling back to the latest imported assistant message."""
    target = peer_target(agent_id, "agent_id")
    client = attachment_transport.require_host_client("meiva.agents.get_last_message")
    return client.agent_last_message(target)


def get_status(agent_id: int | UUID | str) -> AgentStatusRow:
    """Read an agent's UUID, alias, label, and current status by alias or UUID."""
    target = peer_target(agent_id, "agent_id")
    client = attachment_transport.require_host_client("meiva.agents.get_status")
    return client.agent_status(target)
