from __future__ import annotations

from typing import Literal
from uuid import UUID

import meiva.sdk_surface.agent_identity
from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.incarnation.owner_sdk import ReadAgentDirectory, SpawnAgent
from base.api_contracts import agent_contract as _agent_contract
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
from base.api_contracts.agent_contract import GatewayUnavailable as GatewayUnavailable
from base.api_contracts.agent_contract import HarnessNotLaunchable as HarnessNotLaunchable
from base.api_contracts.agent_contract import InvalidModelConfig as InvalidModelConfig
from base.api_contracts.agent_contract import MachineNotRegistered as MachineNotRegistered
from base.api_contracts.agent_contract import SpawnTargetNotAgentRunner as SpawnTargetNotAgentRunner
from base.host.boundary.json_values import is_object_dict
from meiva import gateway_client
from meiva.agents import peers, schedule_capability
from meiva.agents.gateway_rows import (
    AgentDirectoryPage as AgentDirectoryPage,
)
from meiva.agents.gateway_rows import (
    AgentRow as AgentRow,
)
from meiva.agents.gateway_rows import (
    agent_status,
    object_rows,
    optional_integer,
    row_from_dict,
)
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


def list_agents(
    *,
    display_to_user: bool | None = None,
    query: str = "",
    before_id: int | None = None,
    limit: int = 100,
) -> AgentDirectoryPage:
    """Read one page of agents, newest IDs first.

    `display_to_user=True` selects visible agents, `False` selects hidden
    agents, and `None` includes both. Search by label substring or exact ID with
    `query` (at most 200 characters). The page holds at most
    `limit` agents (1 through 200). Continue explicitly with `next_cursor`
    as `before_id`, retaining the same visibility filter and query. A Node
    Agent sees its configured collaboration roster and can inspect the page's
    scope and the number of legacy identities outside that roster.
    """
    display_to_user = coerce_typed(display_to_user, "display_to_user", bool, allow_none=True)
    query = coerce_str(query, "query")
    if len(query) > 200:
        raise ValueError("query must be at most 200 characters")
    before_id = coerce_typed(before_id, "before_id", int, allow_none=True)
    limit = coerce_typed(limit, "limit", int)
    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    if before_id is not None and not 1 <= before_id <= 9223372036854775807:
        raise ValueError("before_id must be a positive bigint agent ID")
    owner = attachment_transport.node_schedule_client() or attachment_transport.node_owner_client()
    if owner is not None:
        directory = owner.read_agents(
            ReadAgentDirectory(
                display_to_user=display_to_user, query=query, before_id=before_id, limit=limit
            )
        )
        return AgentDirectoryPage(
            agents=[
                row_from_dict(
                    {**row.model_dump(mode="json"), "machine": row.original_machine or row.machine}
                )
                for row in directory.agents
            ],
            next_cursor=directory.next_cursor,
            scope=directory.scope,
            uncovered_legacy_count=directory.uncovered_legacy_count,
        )
    page = gateway_client.list_agents(
        display_to_user=display_to_user, query=query, before_id=before_id, limit=limit
    )
    if not is_object_dict(page):
        raise TypeError(f"agents page must be an object, got {type(page).__name__}")
    return AgentDirectoryPage(
        agents=[row_from_dict(row) for row in object_rows(page.get("agents"), "agents")],
        next_cursor=optional_integer(page.get("next_cursor"), "next_cursor"),
    )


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

    The runtime identifies each creation or fork. A replay of the original
    execution recovers its accepted agent ID. Acceptance only records birth.
    Pass the same `operation_key` to recover a Node creation after an uncertain
    response. A Node uses the local parent's approved child profile.

    `prompt` is the first message — make it self-contained; omit it to leave the agent idling.
    `label` names the new agent's role, which peers and the fleet view show; omit it to let the
    system name the agent. `display_to_user` controls whether the new agent appears in the user's sidebar.
    It defaults to False for a spawn or fork.
    Set it to True to make the agent visible to the user from birth.

    `machine` defaults to yours (for a fork of a "claude_code" or "codex" agent, to the source's machine, the only one it can be born on). `config_overlay` carries per-agent config
    fields; keys it does not name follow the shared default. Identity config you do not name
    (the inject/expand lists, prompt shaping) is frozen at spawn; operational knobs follow the
    shared default. Every fresh spawn must supply `config_overlay["llm_model"]`. Choose the
    model under shared memory's `meiva/rulings/model/model-and-provider-policy.md` and specify
    a supported `reasoning_effort` for models with effort levels. An explicitly selected model
    matching the parent's on the same harness may reuse the parent's effort.
    The `harness` key selects the initial runtime loop: "meiva", "claude_code", "codex" or
    "antigravity". It defaults to the parent's harness, or "meiva" for a non-agent caller.
    The model must be supported by that harness. `meiva harness status` lists what the
    local machine can run.
    A harness no launcher can start yet is refused with `HarnessNotLaunchable`
    before any row is written, and so is a fork of an agent born on one.
    `fork_from` copies another agent's conversation and keeps its config: the overlay may then
    only add entries to `skills_to_inject_into_system_prompt` / `skills_to_expand_at_start`
    (anything else raises ForkConfigChangeNotAllowed). A fork keeps its source's harness: naming
    another one fails with `ForkHarnessMismatch`. Forking works for "meiva", "claude_code" and
    "codex" agents; a "claude_code" or "codex" source can only be forked onto its own machine
    (its CLI session is a local file), and an "antigravity" source cannot be forked at all
    (spawn instead).
    A fork taken while that agent is inside a tool call carries the call without its result: the
    new agent sees it as already interrupted, not as work still running, so it checks whether the
    call already took effect instead of repeating it.
    The copy is the whole conversation: the child carries it and pays its size on every call, and
    the parent's own history is unchanged. What the first call costs depends on the harness. On
    "meiva" and "claude_code" it reuses the source's provider cache, so the first call pays only the
    new tokens and a fork is cheaper than a spawn that rereads the same context. On "codex" only the
    static prefix is cached on the first call, so the first call is billed close to full price for
    the whole history; later calls hit the cache. A fork of an external agent starts from the source's
    conversation as it stands when the child first starts, not at the instant of the call: turns the
    source finishes in between are included. The fork's first message tells it the new agent id
    and workspace, and that the identity and memory notes in the history belong to the source.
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


def _validate_spawn_config_overlay(
    fields: dict[str, object],
    declared_harness: _agent_contract.Harness | None,
) -> None:
    from base.packages.plugins.config_registration import validate_config_overlay
    from meiva.sdk_surface.installation import installed

    installation = installed()
    catalog = None if installation is None else installation.catalog
    native_catalog = catalog if declared_harness is _agent_contract.Harness.MEIVA else None
    validate_config_overlay(
        fields,
        None if installation is None else installation.configs,
        models=None if native_catalog is None else native_catalog.models,
        decision_models=None if catalog is None else catalog.decision_models,
        prices=None if native_catalog is None else native_catalog.prices,
        home=process_context.current_context().require_meiva_home(),
    )


# meiva:note
# The machine the request names. A fork without one names none: the gateway decides, because the
# default depends on the source (a fork of an external harness agent can only be born where the
# source's CLI session lives) and the gateway reads the source anyway.
# meiva:link base/lm/harness/docs/fork.md
def _spawn_machine(machine: str | None, fork_from: int | None) -> str | None:
    if machine is not None or fork_from is not None:
        return machine
    return process_context.current_context().require_machine().name()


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
    from base.agents.model.overlay_columns import require_spawn_model, split_overlay_columns

    harness, fields = split_overlay_columns(config)
    owner = attachment_transport.node_owner_client()
    operation_key = coerce_str(operation_key, "operation_key", allow_none=True)
    if owner is not None:
        if fork_from is not None or fields.keys() - {"llm_model", "reasoning_effort"}:
            raise ValueError("Node creation requires a fresh Agent and its approved child profile")
        model, effort = fields.get("llm_model"), fields.get("reasoning_effort")
        if (model is not None and not isinstance(model, str)) or (
            effort is not None and not isinstance(effort, str)
        ):
            raise ValueError("Node child model and reasoning effort must be strings")
        return owner.spawn(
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
    if fork_from is None:
        _ = require_spawn_model(fields)
    spawner = meiva.sdk_surface.agent_identity.require_actor()
    if fields:
        _validate_spawn_config_overlay(fields, harness)
    return gateway_client.spawn(
        spawner=spawner,
        prompt=prompt,
        fork_from=fork_from,
        prompt_source=spawner,
        machine=_spawn_machine(machine, fork_from),
        config=config,
        label=label,
        display_to_user=display_to_user,
        idempotency_key=(
            process_context.current_context().sdk_operation_uid()
            if operation_key is None
            else operation_key
        ),
    )


def interrupt(agent_id: int, message: str, *, operation_key: str | None = None) -> bool:
    """Interrupt the agent's running turn and tell it why; the agent stays alive.

    `message` is mandatory and non-blank. The agent is first told its turn was
    interrupted by you, then receives `message` as a chat from you, so the first
    thing it reads afterwards is your reason. The message is queued before the
    interruption and is delivered either way, whether a turn was running or not.
    Returns True if a running turn was interrupted, or False if the agent was
    already idling and did not need interruption. Background work and shell
    sessions continue independently. On a Node, retain the same operation key
    to confirm a result after an uncertain response."""
    agent_id = coerce_typed(agent_id, "agent_id", int)
    schedule_capability.assert_schedule_capability("agents.interrupt", target_agent_id=agent_id)
    message = coerce_str(message, "message")
    if not message.strip():
        raise ValueError("message must not be blank")
    operation_key = coerce_str(operation_key, "operation_key", allow_none=True)
    owner = attachment_transport.node_owner_client()
    if owner is not None:
        if operation_key is None and process_context.in_exec_turn():
            operation_key = process_context.current_context().sdk_operation_uid()
        return owner.interrupt(agent_id, message, operation_key=operation_key)
    if operation_key is not None:
        raise ValueError("operation_key is supported for Node interruptions")
    status = gateway_client.interrupt(agent_id, message=message)
    match status:
        case "interrupted":
            return True
        case "not_running":
            return False
        case _:
            raise ValueError(f"Invalid interrupt status: {status!r}")


def send_message(
    agent_id: int | UUID | str, content: str, *, operation_key: str | None = None
) -> None:
    """Send a message to a peer and wake it if idle.

    A Node turn uses a UUID or a verified legacy Agent number and an operation
    key retained across retries.
    The message is accepted by the owner's durable outbox before returning.
    A registered Node schedule uses an approved legacy Agent number and returns
    after its local inbox commits the message.
    """
    content = coerce_str(content, "content", allow_types=(list,))
    if attachment_transport.send_schedule_message(agent_id, content, operation_key=operation_key):
        return
    owner = attachment_transport.node_owner_client()
    if owner is not None:
        if operation_key is None:
            raise ValueError("Node messages require an operation_key")
        target = agent_id if isinstance(agent_id, int) else parse_agent_uuid(agent_id)
        owner.send(target, content, operation_key=operation_key)
        return
    if operation_key is not None:
        raise ValueError("operation_key is supported for Node messages")
    legacy_id = coerce_typed(agent_id, "agent_id", int)
    source = meiva.sdk_surface.agent_identity.require_actor()
    gateway_client.send_message(legacy_id, content=content, source=source)


def send_system_note(
    agent_id: int,
    content: str,
    *,
    tag: str,
    idempotency_key: str,
) -> int:
    """Deliver a framework system note to another agent.

    The note appears in the target agent's timeline as a system note (no
    sender prefix, no peer timestamp), not as a chat message from you. `tag`
    selects the note chip from the NoteTag values.

    `idempotency_key` identifies one logical send across your own retries.
    Reuse it only for the same note and policy; a new send needs a new key.

    Returns the durable inbound id. Does not wait for the target to act.
    """
    note = peers.validate_system_note(
        agent_id,
        content,
        tag=tag,
        idempotency_key=idempotency_key,
    )
    source = meiva.sdk_surface.agent_identity.require_actor()
    return gateway_client.send_system_note(
        note.agent_id,
        content=note.content,
        note_tag=note.tag,
        source=source,
        idempotency_key=note.idempotency_key,
    )


def get_last_message(agent_id: int) -> str | None:
    """Return the agent's most recent AI turn text, or None when none yet.

    The text is the agent's latest output, not necessarily addressed to you:
    it may be text sent to another agent or an update for the user, and it is
    not a message inbox. To check whether the agent sent you a message, look
    at the messages you received, not this text. While the agent is working it
    can be a half-finished preamble that ends mid-sentence (often with a
    trailing colon), not a conclusion. A Node reads the latest verified committed
    reply, falling back to the latest imported assistant message."""
    agent_id = coerce_typed(agent_id, "agent_id", int)
    owner = attachment_transport.node_owner_client()
    if owner is not None:
        return owner.agent_last_message(agent_id)
    caller = meiva.sdk_surface.agent_identity.require_actor()
    return gateway_client.get_last_message(agent_id, caller)


def get_status(agent_id: int) -> Literal["running", "idling"]:
    """Read the agent's current status by ID, independently of directory pages."""
    agent_id = coerce_typed(agent_id, "agent_id", int)
    owner = attachment_transport.node_owner_client()
    if owner is not None:
        return owner.agent_status(agent_id)
    return agent_status(gateway_client.get_agent(agent_id)["status"])
