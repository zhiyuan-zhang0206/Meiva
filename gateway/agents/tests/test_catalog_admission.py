import psycopg
import pytest

from base.api_contracts.agent_contract import InvalidModelConfig
from base.db import Database, create_agent
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from base.lm.pricing import PriceBook
from base.packages.plugins import config_registration, plugin_errors
from base.paths import meiva_home
from ops.lifecycle import restart_agent_op
from ops.rpc_schemas import RestartAgentRequest


def _catalog() -> ModelCatalog:
    return ModelCatalog(models={}, bindings={}, stops={}, prices=PriceBook({}, {}))


def test_dto_shape_does_not_construct_a_catalog() -> None:
    request = RestartAgentRequest(
        message="restarting", config_overlay={"llm_model": "test-provider-model"}
    )
    assert request.config_overlay == {"llm_model": "test-provider-model"}
    assert request.config_overlay is not None
    with pytest.raises(plugin_errors.InvalidConfigOverlay, match="not a registered model"):
        config_registration.validate_config_overlay(
            request.config_overlay, configs={}, models={}, home=meiva_home()
        )
    config_registration.validate_config_overlay(
        request.config_overlay,
        configs={},
        models={"test-provider-model": object()},
        home=meiva_home(),
    )


async def test_runner_catalog_refusal_precedes_any_write(
    database: Database, event_bus: EventBus, db_conn: psycopg.Connection
) -> None:
    agent_id = create_agent(db_conn)
    _ = db_conn.execute(
        "INSERT INTO agents_meta(id, status, harness) VALUES(%s,'idling','meiva')",
        (agent_id,),
    )
    db_conn.commit()
    request = RestartAgentRequest(
        message="restarting", config_overlay={"llm_model": "unknown-model"}
    )
    with (
        database.pool(max_size=1) as pool,
        pytest.raises(InvalidModelConfig, match="not a registered model"),
    ):
        _ = await restart_agent_op(
            database,
            event_bus,
            agent_id,
            request,
            pool,
            catalog=_catalog(),
            default_model="test-provider-model",
            home=meiva_home(),
        )
    assert db_conn.execute(
        "SELECT status,config_overlay FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone() == ("idling", None)
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent_id,)
    ).fetchone() == (0,)
