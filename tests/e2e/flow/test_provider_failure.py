import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver
from playwright.sync_api import Page, expect
from psycopg_pool import AsyncConnectionPool

from agent.ownership.tests.ownership_support import admit_owner, agent_row
from base.config import settings
from base.db.code_version_gate import ProcessDbGate
from base.db.tests.identity_rows import create_agent
from base.packages.tests.lm.providers.provider_plugin_support import (
    provider_plugin as provider_plugin,
)
from base.paths import plugins_dir, resolve_meiva_home
from scripts.data_plane_ops.activate_runtime_timeline import activate_agent
from tests.e2e._credentials import gateway_get
from tests.e2e._ports import FRONTEND_URL, GATEWAY_URL


@pytest.fixture
def scenario_env(truncated_db: None, provider_plugin: Callable[..., None]) -> None:
    provider_plugin(dir_name="z_broken_provider")
    (plugins_dir(home=resolve_meiva_home()) / "z_broken_provider" / "provider.py").write_text(
        'raise RuntimeError("private provider startup fault")\n'
    )


async def seed_running_agent(gate: ProcessDbGate) -> tuple[int, int]:
    with psycopg.connect(settings.data_plane.db_url) as conn:
        async with AsyncConnectionPool[psycopg.AsyncConnection](
            settings.data_plane.db_url,
            min_size=1,
            max_size=2,
            kwargs={"autocommit": True, "prepare_threshold": None},
            open=False,
        ) as pool:
            agent_id = agent_row(conn)
            await admit_owner(pool, agent_id, database_gate=gate)
        conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (agent_id,))
        conn.execute("UPDATE agents SET label='Existing work' WHERE id=%s", (agent_id,))
        historical = create_agent(conn)
        conn.execute(
            "INSERT INTO agents_meta (id,status,spawner,display_to_user) "
            "VALUES (%s,'idling','user',FALSE)",
            (historical,),
        )
        conn.commit()
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {"messages": [AIMessage(content="Retained historical reply")]}
    checkpoint["channel_versions"] = {"messages": "1", "__start__": "1"}
    with PostgresSaver.from_conn_string(settings.data_plane.db_url) as saver:
        saver.put(
            {"configurable": {"thread_id": str(historical), "checkpoint_ns": ""}},
            checkpoint,
            {"source": "input", "step": 1, "parents": {}},
            {"messages": "1"},
        )
    activation = await activate_agent(
        settings.data_plane.db_url,
        historical,
        home=resolve_meiva_home(),
        environ={},
        new_id=uuid4,
    )
    assert activation.status.value == "activated", activation.detail
    return agent_id, historical


def test_broken_provider_preserves_browser_history_text_and_stop(
    gateway_proc: str,
    frontend_proc: None,
    playwright_page: Page,
    database_gate: ProcessDbGate,
) -> None:
    with ThreadPoolExecutor(max_workers=1) as executor:
        agent_id, historical = executor.submit(
            asyncio.run, seed_running_agent(database_gate)
        ).result(30)
    unauthorized = gateway_get(f"{GATEWAY_URL}/api/agents", headers={"Authorization": ""})
    assert unauthorized.status_code == 401
    models = gateway_get(f"{GATEWAY_URL}/api/models")
    assert models.status_code == 503 and models.json()["code"] == "model_catalog_unavailable"
    roster_resp = gateway_get(f"{GATEWAY_URL}/api/agents/roster")
    assert roster_resp.status_code == 200
    roster = roster_resp.json()
    assert roster["agents"][0]["supports_vision"] is None
    page = playwright_page
    page.goto(f"{FRONTEND_URL}?agent_id={historical}")
    expect(page.get_by_text("Retained historical reply", exact=True)).to_be_visible(timeout=30_000)
    expect(
        page.get_by_text(
            "Model capabilities are unavailable. You can still send text or request a stop."
        )
    ).to_be_visible()
    page.goto(f"{FRONTEND_URL}?agent_id={agent_id}")
    expect(page.get_by_test_id("composer-input")).to_be_enabled(timeout=30_000)
    expect(page.get_by_role("button", name="Stop current turn")).to_be_enabled()
    page.get_by_test_id("composer-input").fill("durable text while the catalog is unavailable")
    with page.expect_response(
        lambda response: (
            response.url.endswith(f"/api/agents/{agent_id}/messages")
            and response.request.method == "POST"
        )
    ) as sent:
        page.get_by_role("button", name="Send message").click()
    assert sent.value.status == 201
    expect(page.get_by_test_id("composer-input")).to_have_value("")
    with page.expect_response(
        lambda response: response.url.endswith(f"/api/agents/{agent_id}/interrupt")
    ) as stopped:
        page.get_by_role("button", name="Stop current turn").click()
    # meiva:note
    # This stack runs the gateway only: the stop button reaches the interrupt route, whose
    # answer from a home runner is covered by the gateway and ops route tests.
    assert stopped.value.request.method == "POST"
