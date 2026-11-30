from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from psycopg_pool import ConnectionPool

from base.agents.inbox.insert import insert_inbound_message
from base.agents.incarnation.restart_transition import RestartTransition
from base.agents.incarnation.visibility import normalize_legacy_status
from base.agents.model.model_config import validate_restart_model_config
from base.agents.model.overlay_columns import split_overlay_columns
from base.api_contracts.agent_contract import AgentNotFound, AgentStatus, InvalidModelConfig
from base.db import Database
from base.db.rows import IdRow, query_one
from base.db.transaction import write_transaction
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from base.lm.registry import normalize_overlay_llm_model
from base.packages.plugins.config_registration import validate_config_overlay
from base.packages.plugins.plugin_errors import InvalidConfigOverlay
from ops.rpc_schemas import RestartAgentRequest

_log = logging.getLogger(__name__)

SELF_SOURCE = "self"


# meiva:note
# The lifecycle status and stored harness of the agent's row.
@dataclass(frozen=True)
class _AgentRow:
    status: str
    harness: str


def _validate_overlay(
    overlay: dict[str, object], *, target: str, catalog: ModelCatalog, home: Path
) -> None:
    if overlay:
        try:
            validate_config_overlay(
                overlay,
                models=catalog.models if target == "meiva" else None,
                decision_models=catalog.decision_models,
                prices=catalog.prices if target == "meiva" else None,
                home=home,
            )
        except InvalidConfigOverlay as exc:
            raise InvalidModelConfig(str(exc)) from exc


# meiva:note
# Record a restart for the turn boundary and return the command's inbound id.
#
#     The gateway validated the request (target harness launchable on the machine, an explicit
#     model when switching, the overlay, the model) before forwarding it; this writes under the
#     agent row's lock and re-checks only what a race can change: the agent is alive and no
#     earlier restart is still open. A withdrawn model of a native target is settled
#     here with the catalog, as the immediate restart settles it.
def defer_restart_blocking(
    db: Database,
    bus: EventBus,
    agent_id: int,
    body: RestartAgentRequest,
    db_pool: ConnectionPool,
    *,
    catalog: ModelCatalog,
    default_model: str,
    home: Path,
    require_quiescent: bool = False,
) -> int:
    requested, overlay = split_overlay_columns(body.config_overlay)
    with write_transaction(db_pool) as conn:
        row = query_one(
            conn,
            _AgentRow,
            "SELECT status, harness FROM agents_meta WHERE id=%s FOR UPDATE",
            (agent_id,),
        )
        if row is None:
            raise AgentNotFound(f"agent {agent_id} does not exist")
        state = AgentStatus(row.status)
        target = row.harness if requested is None else requested.value
        needs_idle = require_quiescent or (
            not body.at_turn_end and (target != row.harness or target != "meiva")
        )
        if needs_idle and state is AgentStatus.RUNNING:
            raise ValueError(f"agent {agent_id} must be idling before restart")
        _validate_overlay(overlay, target=target, catalog=catalog, home=home)
        source = SELF_SOURCE if body.at_turn_end else body.source
        if overlay and target == "meiva":
            receipt = normalize_overlay_llm_model(overlay, models=catalog.models)
            if receipt is not None:
                _log.warning(
                    "restart overlay llm_model %r is withdrawn; storing the "
                    "registered fallback %r (task #4306)",
                    receipt[0],
                    receipt[1],
                )
            with conn.cursor() as cur:
                validate_restart_model_config(
                    cur,
                    agent_id,
                    overlay,
                    catalog=catalog,
                    default_model=default_model,
                )
        open_row = query_one(
            conn,
            IdRow,
            "SELECT id FROM inbound_messages WHERE agent_id=%s AND kind='restart' "
            "AND status IN ('pending','claimed') ORDER BY id LIMIT 1",
            (agent_id,),
        )
        if open_row is not None:
            raise ValueError(
                f"restart command {open_row.id} of agent {agent_id} is already waiting for the "
                "turn to end; finish the turn instead of requesting another"
            )
        normalize_legacy_status(conn, agent_id)
        return insert_inbound_message(
            conn,
            agent_id,
            body.message,
            source=source,
            kind="restart",
            payload=RestartTransition(target, overlay).payload(),
            database=db,
            bus=bus,
        )
