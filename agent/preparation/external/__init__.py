# meiva:link agent/preparation/external/README.md

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial

from pydantic import TypeAdapter

from agent.preparation.prepare import hook_state_after, plan_hook, prepare_hook
from base.agents.context import MeivaContext
from base.agents.recovery.breaker import HALT_REASON_PREPARATION_IMPORT, record_harness_halt
from base.api_contracts.preparation import (
    HookAttempt,
    HookCallPlan,
    HookDelta,
    HookPayload,
    HookState,
    HookUpdate,
    PreparationHook,
)
from base.db.protocols import AsyncConnectionLike
from base.lm.harness.registry import FileSessionRegistry
from base.log import logger
from base.paths import harness_sessions_dir, workspace_dir

from .calls import dispatch_call, observation
from .frozen import FrozenPreparation as FrozenPreparation
from .frozen import install_frozen_seed as install_frozen_seed
from .frozen import sample_frozen_preparation as sample_frozen_preparation
from .legacy import LegacyPreparationSeed as LegacyPreparationSeed
from .legacy import import_legacy_preparation as import_legacy_preparation
from .model import Activation, ActivationSource, Attempt, Call, PlannedHook, State
from .model import TurnFacts as TurnFacts
from .skill import SKILL_HOOK, SKILL_RECALL, fits_rank_inputs
from .store import PreparationJournal as PreparationJournal
from .store import Store, preparation_journal, preparation_store
from .store import preparation_transaction as preparation_transaction
from .store import sample_preparation_journal as sample_preparation_journal

type Hooks = dict[tuple[str, str], PreparationHook]
type Dispatch = Callable[[HookCallPlan], Awaitable[HookPayload | None]]
_SCORES = TypeAdapter(dict[str, float])


def _hooks(ctx: MeivaContext) -> Hooks:
    hooks = (
        {}
        if ctx.extensions is None
        else {(plugin, hook.name): hook for plugin, hook in ctx.extensions.preparation_hooks()}
    )
    if (
        ctx.agent is not None
        and ctx.catalog is not None
        and ctx.agent.skill_recall.skill_recall_enabled
    ):
        hooks[SKILL_RECALL] = SKILL_HOOK
    return hooks


def _states(state: State) -> dict[tuple[str, str], HookState]:
    return {(hook.plugin, hook.hook): hook for hook in state.hooks}


async def _start_attempt(
    ctx: MeivaContext,
    store: Store,
    attempt_id: str,
    hooks: Hooks,
    facts: Sequence[HookPayload],
    *,
    compacted: bool,
) -> Attempt:
    existing = await store.attempt(attempt_id)
    if existing is not None:
        return existing
    state = await store.state()
    bases = _states(state)
    compact_version = state.compact_version + int(compacted)
    key = HookAttempt(store.agent_id, store.epoch, attempt_id)
    planned: list[PlannedHook] = []
    for ((plugin, name), hook), observed in zip(hooks.items(), facts, strict=True):
        base = bases.get((plugin, name)) or HookState(plugin, name, hook.schema_version, 0, {})
        plans = plan_hook(
            hook, base, attempt=key, compact_version=compact_version, observation=observed
        )
        if (plugin, name) == SKILL_RECALL and not fits_rank_inputs(ctx, plans):
            plans = ()
        planned.append(PlannedHook(base, observed, tuple(Call(plan) for plan in plans)))
    attempt = Attempt(compact_version, tuple(planned))
    if not any(hook.calls for hook in attempt.planned):
        attempt = _prepare_deltas(attempt, attempt_id, hooks)
    await store.write_attempt(attempt_id, attempt)
    return attempt


def _with_call(attempt: Attempt, hook_index: int, call_index: int, call: Call) -> Attempt:
    planned = attempt.planned[hook_index]
    calls = list(planned.calls)
    calls[call_index] = call
    hooks = list(attempt.planned)
    hooks[hook_index] = replace(planned, calls=tuple(calls))
    return replace(attempt, planned=tuple(hooks))


async def _require_attempt(store: Store, attempt_id: str) -> Attempt:
    attempt = await store.attempt(attempt_id)
    if attempt is None:
        raise RuntimeError(f"External preparation lost attempt {attempt_id}")
    return attempt


def _rank_blocked(preceding: Sequence[Call]) -> bool:
    return any(call.result is not None and call.result.get("passed") is False for call in preceding)


async def _claim_call(
    ctx: MeivaContext, agent_id: int, attempt_id: str, hook_index: int, call_index: int
) -> HookCallPlan | None:
    async with preparation_transaction(ctx, agent_id, attempt_ids=(attempt_id,)) as store:
        attempt = await _require_attempt(store, attempt_id)
        if attempt.confirmed:
            return None
        planned = attempt.planned[hook_index]
        call = planned.calls[call_index]
        if call.phase in ("result", "fallback", "skipped"):
            return None
        preceding = planned.calls[:call_index]
        if call.operation == "rank" and _rank_blocked(preceding):
            retired = _with_call(attempt, hook_index, call_index, replace(call, phase="skipped"))
            await store.write_attempt(attempt_id, retired)
            return None
        if call.phase == "dispatching":
            fallback = replace(call, phase="fallback", usage_unknown=True)
            await store.write_attempt(
                attempt_id, _with_call(attempt, hook_index, call_index, fallback)
            )
            return None
        receipt = _with_call(attempt, hook_index, call_index, replace(call, phase="dispatching"))
        await store.write_attempt(attempt_id, receipt)
    return call.plan


async def _run_call(
    ctx: MeivaContext,
    agent_id: int,
    attempt_id: str,
    hook_index: int,
    call_index: int,
    dispatch: Dispatch,
) -> None:
    plan = await _claim_call(ctx, agent_id, attempt_id, hook_index, call_index)
    if plan is None:
        return
    result = await dispatch(plan)
    async with preparation_transaction(ctx, agent_id, attempt_ids=(attempt_id,)) as store:
        attempt = await _require_attempt(store, attempt_id)
        if attempt.confirmed:
            return
        call = attempt.planned[hook_index].calls[call_index]
        if call.phase != "dispatching":
            return
        settled = replace(
            call,
            phase="result" if result is not None else "fallback",
            result=result,
            usage_unknown=result is None,
        )
        await store.write_attempt(attempt_id, _with_call(attempt, hook_index, call_index, settled))


def _call_results(planned: PlannedHook) -> HookPayload:
    facts = dict(planned.facts)
    scores: HookPayload = {}
    for call in planned.calls:
        if call.operation == "rank":
            if call.phase != "result":
                facts["ranking_incomplete"] = True
            elif call.result is not None:
                scores.update(_SCORES.validate_python(call.result["scores"]))
        elif call.result is not None:
            facts.update(call.result)
    facts["scores"] = scores
    return facts


async def _run_calls(
    ctx: MeivaContext, agent_id: int, attempt_id: str, attempt: Attempt, dispatch: Dispatch
) -> None:
    for index, hook in enumerate(attempt.planned):
        run = partial(_run_call, ctx, agent_id, attempt_id, index, dispatch=dispatch)
        start = 0
        if hook.calls and hook.calls[0].operation == "peer_gate":
            await run(0)
            start = 1
        remaining = len(hook.calls) - start
        if remaining == 1:
            await run(start)
        elif remaining > 1:
            async with asyncio.TaskGroup() as group:
                for call_index in range(start, len(hook.calls)):
                    _ = group.create_task(run(call_index))


def _prepare_deltas(attempt: Attempt, attempt_id: str, hooks: Hooks) -> Attempt:
    if attempt.confirmed or attempt.deltas is not None:
        return attempt
    deltas: list[HookDelta] = []
    for planned in attempt.planned:
        base = planned.base
        hook = hooks[(base.plugin, base.hook)]
        if any(call.phase in ("pending", "dispatching") for call in planned.calls):
            raise RuntimeError("External preparation cannot settle a nonterminal call")
        facts = _call_results(planned)
        delta = prepare_hook(
            hook,
            base,
            attempt_id=attempt_id,
            compact_version=attempt.compact_version,
            observation=facts,
            plans=tuple(call.plan for call in planned.calls),
        )
        if delta.update.effects and hook.apply_effect is None:
            raise ValueError(
                f"unsupported External preparation effects for {base.plugin}.{base.hook}"
            )
        deltas.append(delta)
    note = "\n\n".join(note for delta in deltas if (note := delta.update.note)) or None
    return replace(attempt, deltas=tuple(deltas), note=note)


async def _apply_effects(ctx: MeivaContext, agent_id: int, attempt: Attempt, hooks: Hooks) -> None:
    if attempt.confirmed:
        return
    for delta in attempt.deltas or ():
        if not delta.update.effects:
            continue
        hook = hooks[(delta.base.plugin, delta.base.hook)]
        if hook.apply_effect is None:
            raise ValueError(f"missing effect owner for {delta.base.plugin}.{delta.base.hook}")
        workspace = workspace_dir(agent_id, home=ctx.require_meiva_home())
        for effect in delta.update.effects:
            await asyncio.to_thread(hook.apply_effect, workspace, effect)


class ExternalPreparationImportRequiredError(ValueError):
    pass


async def _activate(store: Store, *, absent_provider: str | None = None) -> State:
    state = await store.state()
    if state.activation is not None:
        return state
    source_kind: ActivationSource
    if state.imported_from is not None:
        source_kind = "checkpoint"
        source_id = state.imported_from
    elif (prior := await store.previous_state()) is not None:
        epoch, history = prior
        state = replace(history, imported_from=None, activation=None)
        source_kind = "prior_epoch"
        source_id = str(epoch)
    elif await store.birth_recorded():
        source_kind = "birth"
        source_id = "v1"
    elif absent_provider is not None and await store.first_provider_epoch(absent_provider):
        source_kind = "first_provider_epoch"
        source_id = absent_provider
    else:
        raise ExternalPreparationImportRequiredError(
            f"External preparation for agent {store.agent_id}, epoch {store.epoch} "
            "requires a frozen historical import before the provider can start"
        )
    ready = replace(
        state,
        activation=Activation(source_kind, source_id, await store.unresolved_attempts()),
    )
    await store.write_state(ready)
    return ready


async def _absent_provider(ctx: MeivaContext, agent_id: int) -> str | None:
    incarnation = ctx.original_incarnation
    lease = incarnation.write_lease if incarnation is not None else None
    if ctx.ops_pool is None or (
        lease is not None and (lease.epoch in (None, 0) or lease.session_id)
    ):
        return None
    registry = FileSessionRegistry(harness_sessions_dir(home=ctx.require_meiva_home()))
    harness = ctx.harness.value
    try:
        record = await asyncio.to_thread(registry.load, agent_id, harness=harness)
    except (OSError, ValueError, TypeError):
        logger.opt(exception=True).debug(
            "could not verify the local provider registry for External preparation",
            agent_id=agent_id,
            harness=harness,
        )
        return None
    return harness if record is None else None


async def activate_external_preparation(
    ctx: MeivaContext,
    agent_id: int,
    *,
    before_activation: Callable[[AsyncConnectionLike], Awaitable[None]] | None = None,
) -> None:
    absent_provider = await _absent_provider(ctx, agent_id)
    blocked: ExternalPreparationImportRequiredError | None = None
    async with preparation_transaction(ctx, agent_id, history=True) as store:
        if before_activation is not None:
            if store.conn is None:
                raise RuntimeError("guarded preparation activation requires a database")
            await before_activation(store.conn)
        try:
            _ = await _activate(store, absent_provider=absent_provider)
        except ExternalPreparationImportRequiredError as exc:
            if store.conn is not None:
                await record_harness_halt(store.conn, agent_id, HALT_REASON_PREPARATION_IMPORT)
            blocked = exc
    if blocked is not None:
        raise blocked


async def prepare_external(
    ctx: MeivaContext,
    agent_id: int,
    *,
    attempt_id: str,
    turn: TurnFacts,
    dispatch: Dispatch | None = None,
) -> str | None:
    hooks = _hooks(ctx)
    if not hooks:
        return None
    if not attempt_id:
        raise ValueError("External preparation requires a stable input attempt ID")
    async with preparation_transaction(
        ctx, agent_id, attempt_ids=(attempt_id,), history=True
    ) as store:
        state = await _activate(store)
        attempt = await store.attempt(attempt_id)
        if not turn.has_assistant_reply and state.has_assistant_reply:
            turn = replace(turn, has_assistant_reply=True)
    if attempt is None:
        facts = [await observation(ctx, agent_id, plugin, hook, turn) for plugin, hook in hooks]
        async with preparation_transaction(ctx, agent_id, attempt_ids=(attempt_id,)) as store:
            attempt = await _start_attempt(
                ctx, store, attempt_id, hooks, facts, compacted=turn.compacted
            )
    if attempt.confirmed:
        return None
    if attempt.deltas is None:
        run = dispatch if dispatch is not None else partial(dispatch_call, ctx)
        await _run_calls(ctx, agent_id, attempt_id, attempt, run)
        async with preparation_transaction(ctx, agent_id, attempt_ids=(attempt_id,)) as store:
            current = await _require_attempt(store, attempt_id)
            attempt = _prepare_deltas(current, attempt_id, hooks)
            if attempt is not current:
                await store.write_attempt(attempt_id, attempt)
    await _apply_effects(ctx, agent_id, attempt, hooks)
    return attempt.note


@asynccontextmanager
async def confirmation_journal(
    ctx: MeivaContext, agent_id: int, attempt_ids: Sequence[str]
) -> AsyncGenerator[PreparationJournal | None]:
    if not attempt_ids or not _hooks(ctx):
        yield None
        return
    async with preparation_journal(ctx, agent_id, attempt_ids=attempt_ids) as journal:
        yield journal


async def confirm_external_locked(
    ctx: MeivaContext,
    connection: AsyncConnectionLike,
    journal: PreparationJournal,
    attempt_ids: Sequence[str],
) -> None:
    store = await preparation_store(ctx, journal, connection)
    for attempt_id in attempt_ids:
        await _confirm_attempt(store, attempt_id)


async def confirm_external(ctx: MeivaContext, agent_id: int, *, attempt_id: str) -> None:
    if not _hooks(ctx):
        return
    async with preparation_transaction(ctx, agent_id, attempt_ids=(attempt_id,)) as store:
        await _confirm_attempt(store, attempt_id)


async def _confirm_attempt(store: Store, attempt_id: str) -> None:
    attempt = await store.attempt(attempt_id)
    if attempt is None:
        return
    if attempt.confirmed:
        if attempt.deltas is not None:
            await store.write_attempt(attempt_id, attempt.confirm())
        return
    if attempt.deltas is None:
        raise ValueError(f"External preparation {attempt_id} has not been prepared")
    state = await store.state()
    states = _states(state)
    for delta in attempt.deltas:
        key = (delta.base.plugin, delta.base.hook)
        current = states.get(key, delta.base)
        verified = hook_state_after(delta.base, delta)
        if verified.settled is None:
            raise RuntimeError("confirmed hook state is missing its receipt")
        compacted = replace(verified, settled=replace(verified.settled, update=HookUpdate()))
        if current != compacted:
            _ = hook_state_after(current, delta)
        states[key] = compacted
    await store.write_state(
        replace(
            state,
            compact_version=max(state.compact_version, attempt.compact_version),
            hooks=tuple(states.values()),
        )
    )
    await store.write_attempt(attempt_id, attempt.confirm())


async def record_external_assistant_reply(ctx: MeivaContext, agent_id: int) -> None:
    async with preparation_transaction(ctx, agent_id) as store:
        state = await store.state()
        if not state.has_assistant_reply:
            await store.write_state(replace(state, has_assistant_reply=True))
