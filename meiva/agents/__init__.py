from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from base.agents.incarnation.host_sdk import (
    AgentMessageRow,
    AgentStatusRow,
    ReadAgentDirectory,
    SpawnAgent,
)
from base.agents.incarnation.identity import (
    InvalidAgentIdentityError,
    parse_agent_uuid,
    try_parse_agent_alias,
)
from base.api_contracts.agent_contract import AgentLaunchFailed as AgentLaunchFailed

# Redundant-alias re-exports: importable from this module but deliberately not
# in __all_for_meiva__ — error types never render into the SDK docs every agent carries;
# a traceback names them clearly on the rare occasion one fires. The aliases keep
# pyright from flagging them unused.
from base.api_contracts.agent_contract import AgentNotFound as AgentNotFound
from base.api_contracts.agent_contract import (
    CrossMachineGatewayUnavailable as CrossMachineGatewayUnavailable,
)
from base.api_contracts.agent_contract import ForkCheckpointNotFound as ForkCheckpointNotFound
from base.api_contracts.agent_contract import (
    ForkConfigChangeNotAllowed as ForkConfigChangeNotAllowed,
)
from base.api_contracts.agent_contract import ForkError as ForkError
from base.api_contracts.agent_contract import ForkHarnessMismatch as ForkHarnessMismatch
from base.api_contracts.agent_contract import ForkSourceEmpty as ForkSourceEmpty
from base.api_contracts.agent_contract import HarnessNotLaunchable as HarnessNotLaunchable
from base.api_contracts.agent_contract import InvalidModelConfig as InvalidModelConfig
from base.api_contracts.agent_contract import MachineNotRegistered as MachineNotRegistered
from base.api_contracts.agent_contract import SpawnTargetNotAgentRunner as SpawnTargetNotAgentRunner
from base.api_contracts.agent_roster import DEFAULT_DIRECTORY_LIMIT
from base.api_contracts.agent_roster import AgentDirectoryRow as AgentRow
from base.api_contracts.inbox_delivery import InboxDelivery, parse_inbox_delivery
from meiva.agents import schedule_capability
from meiva.sdk_surface import attachment_transport, process_context
from meiva.sdk_surface.validation import coerce_str, coerce_typed

__all_for_meiva__ = [
    "AgentDirectoryPage",
    "AgentRow",
    "get_last_message",
    "get_status",
    "interrupt",
    "list_agents",
    "send_message",
    "spawn",
]


@dataclass
class AgentDirectoryPage:
    """One page of peers. Pass next_cursor as before_alias to continue."""

    agents: list[AgentRow]
    next_cursor: int | None


def list_agents(
    *,
    display_to_user: bool | None = None,
    query: str = "",
    before_alias: int | None = None,
    limit: int = DEFAULT_DIRECTORY_LIMIT,
) -> AgentDirectoryPage:
    """Read one page of agents, highest aliases first.

    `display_to_user=True` selects visible agents, `False` selects hidden
    agents, and `None` includes both. Search by label substring or exact alias or UUID with
    `query` (at most 200 characters). The page holds at most
    `limit` agents (1 through 200). Continue with `next_cursor` as `before_alias`,
    retaining the same visibility filter and query. A cursor skips remaining agents
    with that alias and all agents with no alias. A truncated page ending with a
    null alias has no continuation.
    """
    request = ReadAgentDirectory(
        display_to_user=coerce_typed(display_to_user, "display_to_user", bool, allow_none=True),
        query=coerce_str(query, "query"),
        before_alias=coerce_typed(before_alias, "before_alias", int, allow_none=True),
        limit=coerce_typed(limit, "limit", int),
    )
    host = attachment_transport.node_schedule_client() or (
        attachment_transport.require_node_host_client("meiva.agents.list_agents")
    )
    directory = host.read_agents(request)
    return AgentDirectoryPage(agents=list(directory.agents), next_cursor=directory.next_cursor)


def spawn(
    prompt: str | None = None,
    fork_from: int | None = None,
    machine: str | None = None,
    config_overlay: dict[str, object] | None = None,
    label: str | None = None,
    *,
    display_to_user: bool = False,
    operation_key: str | None = None,
) -> int:
    """Start a new agent; does not block.

    The machine that runs you creates the agent from your approved child profile.
    Pass the same `operation_key` to recover a creation after an uncertain
    response.

    `prompt` is the first message — make it self-contained; omit it to leave the agent idling.
    `label` names the new agent's role, which peers and the fleet view show; omit it to let the
    system name the agent. `display_to_user` controls whether the new agent appears in the user's
    sidebar; it defaults to False. `machine` defaults to yours.
    `config_overlay` must supply `llm_model` and may supply `reasoning_effort` and `harness`
    ("meiva", "claude_code", "codex" or "antigravity", default the parent's); any other key is
    refused. Choose the model under shared memory's
    `meiva/rulings/model/model-and-provider-policy.md`. `fork_from` is refused: the machine
    creates fresh agents only.
    """
    return spawn_impl(
        prompt=prompt,
        fork_from=fork_from,
        machine=machine,
        config=config_overlay,
        label=label,
        display_to_user=display_to_user,
        operation_key=operation_key,
    )


def spawn_impl(
    *,
    prompt: str | None,
    fork_from: int | None,
    machine: str | None,
    config: dict[str, object] | None,
    label: str | None,
    display_to_user: bool,
    operation_key: str | None = None,
) -> int:
    prompt = coerce_str(prompt, "prompt", allow_none=True)
    fork_from = coerce_typed(fork_from, "fork_from", int, allow_none=True)
    machine = coerce_str(machine, "machine", allow_none=True)
    config = coerce_typed(config, "config", dict, allow_none=True)
    label = coerce_str(label, "label", allow_none=True)
    display_to_user = coerce_typed(display_to_user, "display_to_user", bool)
    operation_key = coerce_str(operation_key, "operation_key", allow_none=True)
    from base.agents.model.overlay_columns import require_spawn_model, split_overlay_columns

    harness, fields = split_overlay_columns(config)
    host = attachment_transport.require_node_host_client("meiva.agents.spawn")
    if fork_from is not None or fields.keys() - {"llm_model", "reasoning_effort"}:
        raise ValueError("Node creation requires a fresh Agent and its approved child profile")
    model = require_spawn_model(fields)
    effort = fields.get("reasoning_effort")
    if effort is not None and not isinstance(effort, str):
        raise ValueError("Node child reasoning effort must be a string")
    return host.spawn(
        SpawnAgent(
            operation_key=operation_key,
            prompt=prompt,
            label=label,
            harness=harness,
            model=model,
            reasoning_effort=effort,
            machine=machine,
            display_to_user=display_to_user,
        )
    )


def _peer_target(agent_id: object) -> int | UUID:
    if isinstance(agent_id, str | UUID):
        try:
            return parse_agent_uuid(agent_id)
        except InvalidAgentIdentityError:
            if isinstance(agent_id, str) and (alias := try_parse_agent_alias(agent_id)) is not None:
                return alias
            raise
    return coerce_typed(agent_id, "agent_id", int)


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
    target = _peer_target(agent_id)
    schedule_capability.assert_schedule_capability(
        "agents.interrupt", target_agent_id=target if isinstance(target, int) else None
    )
    message = coerce_str(message, "message")
    if not message.strip():
        raise ValueError("message must not be blank")
    operation_key = coerce_str(operation_key, "operation_key", allow_none=True)
    host = attachment_transport.require_node_host_client("meiva.agents.interrupt")
    if operation_key is None and process_context.in_exec_turn():
        operation_key = process_context.current_context().sdk_operation_uid()
    return host.interrupt(target, message, operation_key=operation_key)


def send_message(
    agent_id: int | UUID | str,
    content: str,
    *,
    operation_key: str | None = None,
    delivery: Literal["steer", "queue"] | None = None,
) -> None:
    """Send a message to a peer and wake it if idle.

    A Node turn uses a UUID or a verified legacy Agent number and an operation
    key retained across retries.
    The message is accepted by the machine's durable outbox before returning.
    A registered Node schedule uses an approved legacy Agent number and returns
    after its local inbox commits the message.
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
    if attachment_transport.send_schedule_message(
        agent_id, content, operation_key=operation_key, delivery=choice
    ):
        return
    host = attachment_transport.require_node_host_client("meiva.agents.send_message")
    if operation_key is None:
        raise ValueError("Node messages require an operation_key")
    target = _peer_target(agent_id)
    host.send(target, content, operation_key=operation_key, delivery=choice)


def get_last_message(agent_id: int | UUID | str) -> AgentMessageRow:
    """Return the agent's identity and its most recent AI turn text, if any.

    The text is the agent's latest output, not necessarily addressed to you:
    it may be text sent to another agent or an update for the user, and it is
    not a message inbox. To check whether the agent sent you a message, look
    at the messages you received, not this text. While the agent is working it
    can be a half-finished preamble that ends mid-sentence (often with a
    trailing colon), not a conclusion. A Node reads the latest verified committed
    reply, falling back to the latest imported assistant message."""
    target = _peer_target(agent_id)
    host = attachment_transport.require_node_host_client("meiva.agents.get_last_message")
    return host.agent_last_message(target)


def get_status(agent_id: int | UUID | str) -> AgentStatusRow:
    """Read an agent's UUID, alias, label, and current status by alias or UUID."""
    target = _peer_target(agent_id)
    host = attachment_transport.require_node_host_client("meiva.agents.get_status")
    return host.agent_status(target)
