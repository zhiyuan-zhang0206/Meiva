from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from psycopg_pool import ConnectionPool

from base import telemetry
from base.agents.birth.creation_identity import CreationConflictError
from base.agents.incarnation.visibility import (
    has_visibility_column,
    normalize_legacy_status,
    set_visibility,
)
from base.agents.labels import publish_label_updated
from base.agents.observation import roster
from base.agents.observation import snapshot as snapshot_module
from base.api_contracts.agent_contract import AgentNotFound, AgentStatus
from base.db.rows import IdRow, query_one
from base.db.transaction import write_transaction
from base.events.live.announce import publish_agent_updated
from base.telemetry.audit_events import prepare_event_log, record_audit
from gateway.agents.creation import (
    create_and_launch_agent,
    scoped_creation_key,
)
from gateway.agents.schemas import (
    AgentRow,
    AgentVisibilityPatch,
    AgentVisibilityResult,
    LabelPatchRequest,
)
from gateway.http.auth.request_principal import PRINCIPAL_SCOPE, SCOPE_HEADER, has_human_credential
from gateway.http.config import gateway_clock, gateway_ensure_harnesses, gateway_rpc, gateway_state
from gateway.http.model_catalog import (
    catalog_for_observation,
    request_catalog,
    request_default_model,
    require_model_catalog,
)
from gateway.inspect import neighbors
from gateway.inspect.schemas import BornChainResponse, BornChainRow
from gateway.inspect.shell_activity import read_shell_activity
from gateway.schemas.models import ModelsResponse
from ops.rpc_schemas import (
    SpawnAgentRequest,
    SpawnedAgent,
)

router = APIRouter()


@router.patch(
    "/api/agents/{agent_id}",
    status_code=204,
    description='Manually set / reset an agent label.\n\nbody.label non-empty: UPDATE directly. Empty string (after strip):\nUPDATE label=NULL to reset back to "not set"; frontend re-displays\nfallback `#N`. Both cases also set `label_user_set=TRUE` — sticky bit\nso the background LLM CAS no longer overwrites (otherwise after the\nuser resets, the LLM would still match `label IS NULL` and rename it,\ndefeating the reset intent). The change and its `label_change` audit fact commit\ntogether; both cases publish LabelUpdated so SSE pushes in real time.\n\n404: agent_id does not exist.',
)
async def patch_agent(agent_id: int, body: LabelPatchRequest, request: Request) -> Response:

    new_label: str | None = body.label if body.label else None
    await asyncio.to_thread(
        _patch_label_blocking, gateway_state(request).db_pool, agent_id, new_label, body.source
    )
    await publish_label_updated(gateway_state(request).bus, agent_id, new_label)
    return Response(status_code=204)


def _patch_visibility_blocking(
    pool: ConnectionPool, agent_id: int, *, visible: bool
) -> bool | None:
    with write_transaction(pool) as conn:
        row = query_one(conn, IdRow, "SELECT id FROM agents_meta WHERE id = %s", (agent_id,))
        if row is None:
            raise AgentNotFound(f"agent {agent_id} does not exist")
        if not has_visibility_column(conn):
            return None
        normalized = normalize_legacy_status(conn, agent_id)
        changed = set_visibility(conn, agent_id, visible=visible)
        return normalized or changed is True


@router.patch(
    "/api/agents/{agent_id}/visibility",
    description="Set agent visibility. Older databases report their effective visible default.",
)
async def patch_agent_visibility(
    agent_id: int, body: AgentVisibilityPatch, request: Request
) -> AgentVisibilityResult:
    state = gateway_state(request)
    changed = await asyncio.to_thread(
        _patch_visibility_blocking, state.db_pool, agent_id, visible=body.display_to_user
    )
    if changed:
        await publish_agent_updated(state.bus, agent_id)
    return AgentVisibilityResult(
        display_to_user=True if changed is None else body.display_to_user,
        supported=changed is not None,
    )


@router.get(
    "/api/models",
    description="List selectable LLM models (grouped by provider).\n\nRoster and tuning come from the model registry; current rates come from\nthe versioned pricing catalog.",
)
def get_models(request: Request) -> ModelsResponse:

    from base.lm.pricing import rates_at
    from base.lm.registry import explain_setting
    from gateway.schemas.models import ModelInfo, ModelPricing

    catalog = require_model_catalog(request)

    models: dict[str, ModelInfo] = {}
    for provider, model_list in catalog.supported_models.items():
        for model in model_list:
            spec = catalog.models[model]
            rates = rates_at(model, input_tokens=0, prices=catalog.prices)
            if rates is None:
                raise RuntimeError(f"spawnable model {model!r} has no current catalog price")
            pricing = ModelPricing(
                input=rates.cache_miss,
                cache_read=rates.cache_hit,
                output=rates.output,
                cache_write_5m=rates.cache_write_5m,
                cache_write_1h=rates.cache_write_1h,
                cache_write_30m=rates.cache_write_30m,
            )

            resolved_effort = explain_setting(
                "reasoning_effort", model=model, explicit=None, models=catalog.models
            ).value
            models[model] = ModelInfo(
                provider=provider,
                context_window=spec.context_window or 0,
                pricing=pricing,
                reference_tps=spec.reference_tps,
                fast_of=spec.fast_of,
                reasoning_effort_options=(
                    list(spec.effort_levels) if spec.effort_levels is not None else None
                ),
                reasoning_effort_default=resolved_effort or None,
                superseded_by=spec.superseded_by,
            )

    return ModelsResponse(
        providers=dict(catalog.supported_models),
        models=models,
    )


@router.get(
    "/api/agents",
    description="Read one directory page. Filter the directory by visibility, label or ID. The legacy terminated scope selects hidden agents.",
)
async def get_agents(
    request: Request,
    scope: Annotated[roster.AgentDirectoryScope, Query()] = "live",
    query: Annotated[str, Query(max_length=200)] = "",
    before_id: Annotated[int | None, Query(gt=0, le=9223372036854775807)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    display_to_user: Annotated[bool | None, Query()] = None,
) -> roster.AgentDirectoryPage:

    state = gateway_state(request)
    shells = await read_shell_activity(
        state.db,
        rpc=gateway_rpc(request),
        timeout_s=state.gateway_config.status_probe_timeout_seconds,
    )

    def read() -> roster.AgentDirectoryPage:
        with state.db_pool.connection() as conn:
            return roster.list_directory(
                conn,
                catalog=catalog_for_observation(request_catalog(request)),
                scope=scope,
                query=query,
                before_id=before_id,
                limit=limit,
                display_to_user=display_to_user,
                default_model=request_default_model(request),
                shell_counts=shells,
            )

    return await asyncio.to_thread(read)


@router.get(
    "/api/agents/roster",
    description="Read the live tree and its necessary ancestor links in one snapshot.",
)
async def get_agent_roster(request: Request) -> roster.AgentRoster:

    state = gateway_state(request)
    shells = await read_shell_activity(
        state.db,
        rpc=gateway_rpc(request),
        timeout_s=state.gateway_config.status_probe_timeout_seconds,
    )

    def read() -> roster.AgentRoster:
        with state.db_pool.connection() as conn:
            return roster.select_roster(
                conn,
                catalog=catalog_for_observation(request_catalog(request)),
                default_model=request_default_model(request),
                shell_counts=shells,
            )

    return await asyncio.to_thread(read)


def _patch_label_blocking(
    pool: ConnectionPool, agent_id: int, new_label: str | None, source: str
) -> None:

    with write_transaction(pool) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE agents SET label=%s, label_user_set=TRUE WHERE id=%s",
                (new_label, agent_id),
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
        label_event = record_audit(
            conn,
            prepare_event_log(
                event_type="label_change",
                agent_id=agent_id,
                source=f"agent:{agent_id}" if source == "self" else source,
                payload={"new_label": new_label},
            ),
        )
    telemetry.emit_prepared(label_event)


@router.post(
    "/api/keyed/v1/agents",
    status_code=201,
    response_model_exclude_none=True,
    description="Create or fork an agent through principal-bound keyed admission.\n\nSpawn is HTTP-uniform: every spawn funnels through\n`create_and_launch_agent`, which creates the agent row in the gateway\nprocess (the main data-plane identity — the target runner's ops server\nruns as the least-privilege `meiva_runner` role and cannot INSERT agents)\nand forwards a launch-only op to the target runner's ops server, whether\nthe runner is remote or co-located on this box (localhost) — one code\npath, uniform logs/traces, no in-process shortcut. Auto label generation\nis done asynchronously by the services/derived/labeler daemon — does not block\nthe spawn response.\n\nPlain and fork first prompts commit with the row. The fork marker precedes\nits chat in that transaction. InboundArrived is a best-effort live hint;\nthe pending scan recovers a missed wake.\n\nbody.machine = None targets the local machine (which must be a registered\nagent-runner).\n\nCallers must keep the key fixed for one intent: a retry replays the retained\nbirth instead of creating another agent.\n\n400: the target machine is registered but has no agent-runner capability\n(wire `reason='spawn_target_not_agent_runner'`). 404: the target is not in the\nregistry. 409: the fork source has no available checkpoint or provider session,\nor the key already identifies a different request. 422: the scope header is\nnot principal-v1.",
)
async def post_guarded_agents(
    body: SpawnAgentRequest,
    request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
    idempotency_scope: str | None = Header(None, alias=SCOPE_HEADER),
) -> SpawnedAgent:

    if idempotency_scope is not None and idempotency_scope != PRINCIPAL_SCOPE:
        raise HTTPException(status_code=422, detail="guarded creation requires principal-v1 scope")
    key = scoped_creation_key(request, idempotency_key, operation_path="/api/keyed/v1/agents")
    try:
        return await create_and_launch_agent(
            body,
            None,
            gateway_state(request).db_pool,
            gateway_state(request).db,
            gateway_state(request).bus,
            catalog=require_model_catalog(request),
            authority=gateway_state(request).config_authority,
            creation_key=key,
            default_display_to_user=has_human_credential(request),
            gateway_machine=gateway_state(request).machine.name(),
            clock=gateway_clock(request),
            rpc=gateway_rpc(request),
            ensure_harnesses=gateway_ensure_harnesses(request),
            environ=gateway_state(request).gateway_process.config.process_environment(),
        )
    except CreationConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/api/agents/{agent_id}",
    description="Full detail addressed by ID, including terminated agents outside loaded pages.\n\nThe browser and SDK status readers use this independent selection boundary.\nNotice bodies stay here and in the Inbox; directory cards contain counts.\nA nonexistent ID returns 404 rather than falling back to another agent.",
)
def get_agent(agent_id: int, request: Request) -> AgentRow:

    with gateway_state(request).db_pool.connection() as conn:
        snap = snapshot_module.select_one(
            conn,
            agent_id,
            catalog=catalog_for_observation(request_catalog(request)),
            default_model=request_default_model(request),
        )
    if snap is None:
        raise AgentNotFound(f"agent {agent_id} does not exist")
    return AgentRow.model_validate(snap.model_dump())


@router.get(
    "/api/agents/{agent_id}/born-chain",
    description="The immutable birth chain above `agent_id`, nearest ancestor first\n(1 = direct birth parent) — one recursive `agents_meta.born_spawner` walk.\n\nThe light half of `/neighbors`, and separate on purpose: the inherited\nmemory context note resolves this chain at every window establishment, and\nit must not drag the tie graph's frozen-archive read + Loki live tail into\nthat path. Adds `machine` (which ancestors a reader can open locally) and\nkeeps `status` (the chain includes terminated ancestors). Terminates only\nwhen `born_spawner` is not an `agent:N` value (a user / external spawn).\n\n404: agent_id does not exist (AgentNotFound -> handler returns 404 + reason).",
)
def get_agent_born_chain(agent_id: int, request: Request) -> BornChainResponse:

    with gateway_state(request).db_pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM agents_meta WHERE id = %s", (agent_id,))
        if cur.fetchone() is None:
            raise AgentNotFound(f"agent {agent_id} does not exist")
    chain = neighbors.born_chain(gateway_state(request).db_pool, root=agent_id)
    detail: dict[int, tuple[str | None, str, str | None]] = {}
    ids = [r[0] for r in chain]
    if ids:
        with gateway_state(request).db_pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT t.id, t.label, m.status, m.machine
                FROM agents t
                JOIN agents_meta m ON m.id = t.id
                WHERE t.id = ANY(%s)
                """,
                (ids,),
            )
            detail = {r[0]: (r[1], AgentStatus(r[2]), r[3]) for r in cur.fetchall()}
    return BornChainResponse(
        ancestors=[
            BornChainRow(
                agent_id=agent,
                label=detail.get(agent, (None, "idling", None))[0],
                status=detail.get(agent, (None, "idling", None))[1],
                machine=detail.get(agent, (None, "idling", None))[2],
                depth=depth_found,
            )
            for agent, depth_found, _score in chain
        ]
    )
