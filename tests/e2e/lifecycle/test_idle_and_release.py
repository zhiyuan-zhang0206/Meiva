from __future__ import annotations

import pytest
from playwright.sync_api import expect

from base.api_contracts.agent_contract import AgentStatus
from tests.e2e._credentials import gateway_post
from tests.e2e._db import wait_for_status
from tests.e2e.fixture_environment import E2EEnv


@pytest.mark.scenario("tests.e2e.fakes.scenarios.lifecycle_idle:build")
@pytest.mark.parametrize("release", [False, True], ids=["idle", "released"])
def test_a_message_wakes_the_same_agent_for_another_turn(e2e_env: E2EEnv, release: bool) -> None:
    page, agent_id = e2e_env.page, e2e_env.agent_id
    page.goto(e2e_env.agent_url)
    page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=10_000)

    composer = page.get_by_test_id("composer-input")
    send = page.get_by_test_id("composer-send")
    replies = page.get_by_text("I finished this turn.", exact=True)

    composer.fill("First task")
    send.click()
    expect(replies).to_have_count(1)
    wait_for_status(agent_id, AgentStatus.IDLING.value)

    if release:
        response = gateway_post(
            f"{e2e_env.gateway_url}/api/agents/{agent_id}/release",
            json={"source": "user"},
            timeout=90,
        )
        response.raise_for_status()
        wait_for_status(agent_id, AgentStatus.IDLING.value)

    composer.fill("Follow-up task")
    send.click()
    expect(replies).to_have_count(2)
    wait_for_status(agent_id, AgentStatus.IDLING.value)
