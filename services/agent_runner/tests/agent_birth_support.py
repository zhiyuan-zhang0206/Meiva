from __future__ import annotations

import psycopg
from psycopg.types.json import Jsonb

from base.agents.birth.spawn import create_agent_row
from base.agents.inbox.wake import publish_inbound_wake
from base.clock import SYSTEM_TIMERS
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.machine import MachineIdentityReader
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog


def spawn_agent(
    *,
    spawner: str = "user",
    fork_from: int | None = None,
    fork_checkpoint: str | None = None,
    config: dict[str, object] | None = None,
    label: str | None = None,
    prompt: str | None = None,
    prompt_source: str | None = None,
    harness: str | None = None,
    config_authority: ConfigAuthority,
    model_catalog: ModelCatalog,
    database_gate: ProcessDbGate,
    local_machine: MachineIdentityReader,
) -> int:
    bus = EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS)
    if config is None and fork_from is None and not spawner.startswith("agent:"):
        config = {"llm_model": "deepseek-flash", "reasoning_effort": "max"}
    agent_id, _birth_config, _prompt_id, _attempt_id = create_agent_row(
        Database.from_settings(gate=database_gate),
        bus,
        spawner=spawner,
        fork_from=fork_from,
        fork_checkpoint=fork_checkpoint,
        machine=local_machine.name(),
        config=config,
        label=label,
        prompt=prompt,
        prompt_source=prompt_source,
        harness=harness,
        catalog=model_catalog,
        authority=config_authority,
    )
    publish_inbound_wake(Database.from_settings(gate=database_gate), bus, agent_id, "0")
    return agent_id


def insert_checkpoint(
    db: psycopg.Connection,
    agent_id: int,
    ckpt_id: str,
    parent_id: str | None = None,
    *,
    channel_versions: dict[str, str] | None = None,
    compact_boundary: bool = False,
) -> None:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_id, parent_checkpoint_id, "
            "checkpoint, metadata) VALUES (%s, %s, %s, %s, %s)",
            (
                str(agent_id),
                ckpt_id,
                parent_id,
                Jsonb({"channel_versions": channel_versions or {}}),
                Jsonb({"compact_boundary": True} if compact_boundary else {}),
            ),
        )
    db.commit()
