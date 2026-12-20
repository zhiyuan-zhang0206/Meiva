from __future__ import annotations

from datetime import timedelta

import httpx

from ._fakes import (
    OBJ,
    ROWS,
    TEST_TOKEN,
    call_tool,
    fixture_agent_uuid,
    init_session,
    make_unit_app,
)


async def test_mcp_set_steps_validation_and_timestamps_unit() -> None:
    app, now_box, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await init_session(client, hdrs)
        claimed = await call_tool(
            client,
            1,
            "register_agent",
            {"label": "Steps Agent"},
            session_hdrs,
        )
        claimed_uuid = str(OBJ.validate_python(claimed["structuredContent"])["uuid"])

        first = await call_tool(
            client,
            2,
            "set_steps",
            {
                "caller": fixture_agent_uuid(1),
                "goal": "Inspect the schema and write its tests",
                "steps": [
                    {"title": "Inspect schema", "status": "in_progress"},
                    {"title": "Write tests", "status": "pending"},
                ],
            },
            session_hdrs,
        )
        assert first["isError"] is False
        first_data = OBJ.validate_python(first["structuredContent"])
        assert first_data["agent_uuid"] == claimed_uuid
        assert first_data["goal"] == "Inspect the schema and write its tests"
        assert first_data["max_visible_items"] == 6
        first_steps = ROWS.validate_python(first_data["steps"])
        assert len(first_steps) == 2
        t0_iso = first_steps[0]["status_changed_at"]

        now_box[0] = now_box[0] + timedelta(minutes=2)
        second = await call_tool(
            client,
            3,
            "set_steps",
            {
                "caller": fixture_agent_uuid(1),
                "goal": "Inspect the schema and write its tests",
                "steps": [
                    {"title": "Inspect schema", "status": "done"},
                    {"title": "Write tests", "status": "pending"},
                    {
                        "title": "Waiting for user sign-off",
                        "status": "in_progress",
                    },
                ],
            },
            session_hdrs,
        )
        assert second["isError"] is False
        second_data = OBJ.validate_python(second["structuredContent"])
        assert second_data["goal"] == "Inspect the schema and write its tests"
        second_steps = ROWS.validate_python(second_data["steps"])
        assert second_steps[0]["status_changed_at"] != t0_iso
        assert second_steps[1]["status_changed_at"] == t0_iso
        assert second_steps[2]["title"] == "Waiting for user sign-off"
        assert second_steps[2]["status"] == "in_progress"

        await _assert_clears_without_goal(client, session_hdrs)

        await _assert_invalid_step_requests(client, session_hdrs)


async def _assert_clears_without_goal(
    client: httpx.AsyncClient, session_hdrs: dict[str, str]
) -> None:
    cleared = await call_tool(
        client, 4, "set_steps", {"caller": fixture_agent_uuid(1), "steps": []}, session_hdrs
    )
    assert cleared["isError"] is False
    cleared_data = OBJ.validate_python(cleared["structuredContent"])
    assert cleared_data["goal"] is None
    assert cleared_data["steps"] == []


async def _assert_invalid_step_requests(
    client: httpx.AsyncClient, session_hdrs: dict[str, str]
) -> None:
    bad_cases: tuple[tuple[int, dict[str, object]], ...] = (
        (10, {}),
        (11, {"steps": "not-a-list"}),
        (12, {"steps": [], "extra": 1}),
        (13, {"goal": "x", "steps": [{"title": "x", "status": "invalid"}]}),
        (14, {"goal": "x", "steps": [{"title": "x", "status": "blocked"}]}),
        (15, {"goal": "x", "steps": [{"title": "x", "status": "done", "blocked_reason": "why"}]}),
        (16, {"goal": "x", "steps": [{"title": "   ", "status": "pending"}]}),
        (17, {"goal": "x", "steps": [{"title": f"s{i}", "status": "pending"} for i in range(31)]}),
        (18, {"steps": [{"title": "x", "status": "pending"}]}),
        (19, {"goal": "   ", "steps": [{"title": "x", "status": "pending"}]}),
        (20, {"goal": "g" * 201, "steps": [{"title": "x", "status": "pending"}]}),
        (21, {"goal": "x", "steps": []}),
        (22, {"goal": "", "steps": []}),
        (23, {"goal": "   ", "steps": []}),
    )
    for rpc_id, bad_args in bad_cases:
        bad = await call_tool(
            client,
            rpc_id,
            "set_steps",
            {**bad_args, "caller": fixture_agent_uuid(1)},
            session_hdrs,
        )
        assert bad["isError"] is True
        if rpc_id in {13, 14, 18, 19, 21, 22, 23}:
            content = ROWS.validate_python(bad["content"])
            text = str(content[0]["text"])
            if rpc_id in {13, 14}:
                assert "'pending', 'in_progress', 'done' or 'skipped'" in text
            elif rpc_id in {21, 22, 23}:
                assert "clearing steps takes no goal" in text
                assert "pass goal with the steps" not in text
            else:
                assert "goal" in text
