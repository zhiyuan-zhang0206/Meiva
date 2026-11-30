from __future__ import annotations

from dataclasses import replace
from typing import TypeGuard

from agent.preparation.prompt.context_notes import machine_clause, own_label
from agent.preparation.prompt.live import effective_sdk_disable
from agent.preparation.prompt.sdk_scope import disabled_by_sdk_config
from agent.preparation.prompt.system_prompt import build_harness_system_prompt
from base.agents.context import MeivaContext
from base.agents.messages.delivery.retry_io import retryable_database_error
from base.host.atomic_io import write_text_atomic
from base.lm.harness.handoff import ClusterFact, Handoff, instructions_path
from base.lm.harness.wiring import HANDOFF_INSTRUCTION, handoff_for
from base.log import logger
from base.paths import workspace_dir


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


_CLUSTER_QUERY_ATTEMPTS = 3


def _query_machines(ctx: MeivaContext) -> list[tuple[object, ...]]:
    for attempt in range(1, _CLUSTER_QUERY_ATTEMPTS + 1):
        try:
            with ctx.sql.cursor() as cur:
                cur.execute(
                    "SELECT name, role, description FROM machines WHERE paused_at IS NULL ORDER BY name"
                )
                return cur.fetchall()
        except Exception as exc:
            if attempt >= _CLUSTER_QUERY_ATTEMPTS or not retryable_database_error(exc):
                raise
            ctx.sql.close()
    raise AssertionError("unreachable")


def cluster_facts(ctx: MeivaContext) -> tuple[ClusterFact, ...]:
    if ctx.ops_pool is None or ctx.identity is None:
        machine = machine_clause(ctx)
        return (ClusterFact(machine, "agent-runner"),) if machine else ()
    try:
        rows = _query_machines(ctx)
    except Exception:
        logger.opt(exception=True).warning(
            "Failed to query machines table for handoff cluster facts; using local machine clause"
        )
        machine = machine_clause(ctx)
        return (ClusterFact(machine, "agent-runner"),) if machine else ()
    facts: list[ClusterFact] = []
    for name, role, description in rows:
        if _is_object_list(role):
            role_str = ", ".join(str(r) for r in role) or "host"
        else:
            role_str = str(role or "host")
        desc = f"{role_str} ({description})" if description else role_str
        facts.append(ClusterFact(str(name), desc))
    return tuple(facts)


def build_grounded_handoff(ctx: MeivaContext, *, agent_id: int) -> Handoff:
    slices = ctx.require_agent()
    catalog = ctx.require_catalog()
    extensions = ctx.plugin_registry()
    prompt_body = build_harness_system_prompt(
        extensions,
        slices,
        agent_id=agent_id,
        catalog=catalog,
        home=ctx.require_meiva_home(),
        environ=ctx.require_environ(),
        harness=ctx.harness,
    )
    instruction_parts = [p for p in (prompt_body, HANDOFF_INSTRUCTION) if p]
    instruction = "\n\n".join(instruction_parts)
    label = (
        own_label(ctx, agent_id) if ctx.ops_pool is not None and ctx.identity is not None else None
    )
    cluster = cluster_facts(ctx)
    from base.lm.registry import resolve_setting

    handoff = handoff_for(
        ctx.harness,
        model=slices.brain.llm_model,
        reasoning_effort=resolve_setting(
            "reasoning_effort",
            model=slices.brain.llm_model,
            models=catalog.models,
            explicit=slices.overrides.reasoning_effort,
        )
        or None,
        agent_id=agent_id,
        machine=machine_clause(ctx) or "",
        workspace=workspace_dir(agent_id, home=ctx.require_meiva_home()),
        home=ctx.require_meiva_home(),
        instruction=instruction,
        label=label,
        cluster=cluster,
        contributions=tuple(hc for _, hc in extensions.harness_contributions(ctx.harness)),
    )
    from base.agents.messages.reply_intent import delivery_disabled_entries

    disabled = effective_sdk_disable(
        (*slices.prompt.sdk_disable, *delivery_disabled_entries(slices.prompt.user_delivery_mode))
    )
    filtered_entries = tuple(
        entry
        for entry in handoff.entries
        if entry.name == "meiva"
        or not disabled_by_sdk_config(entry.name.removeprefix("meiva."), disabled)
    )
    return _with_instructions_file(replace(handoff, entries=filtered_entries))


# meiva:link agent/graph/docs/harness-turn.md
def _with_instructions_file(handoff: Handoff) -> Handoff:
    path = instructions_path(handoff.workspace)
    try:
        write_text_atomic(path, handoff.render(), mode=0o600, sync_file=False)
    except OSError:
        logger.opt(exception=True).warning(
            "Could not save the handoff instructions to {path}; the first message will carry "
            "no pointer to it",
            path=str(path),
            event="handoff_instructions_file_failed",
            agent_id=handoff.agent_id,
        )
        return handoff
    return handoff.with_reference_file(path)


# meiva:link agent/graph/docs/context-notes/context-notes.md
# meiva:link agent/graph/docs/harness-turn.md
