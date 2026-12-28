from __future__ import annotations

import httpx

from ._fakes import TEST_TOKEN, call_tool, init_session, make_unit_app


async def test_peer_tool_strict_schemas_reject_invalid_arguments_unit() -> None:
    app, _now, _backend = make_unit_app()
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        session_hdrs = await init_session(client, hdrs)
        for name, arguments in (
            ("send_message", {"caller": "u-305", "to": 305}),
            ("send_message", {"caller": "u-305", "to": True, "content": "hi"}),
            (
                "send_message",
                {"caller": "u-305", "to": 305, "content": "hi", "delivery": "later"},
            ),
            ("send_message", {"caller": "u-305", "to": 305, "content": "hi", "extra": True}),
            ("spawn_agent", {"caller": "u-305", "model": "m"}),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": None}),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": ""}),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": "   "}),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": "a\nb"}),
            (
                "spawn_agent",
                {"caller": "u-305", "model": "m", "label": "worker", "harness": "bogus"},
            ),
            ("spawn_agent", {"caller": "u-305", "model": "m", "label": "worker", "extra": True}),
            ("interrupt_agent", {}),
            ("interrupt_agent", {"agent": 305, "message": 1}),
            ("interrupt_agent", {"agent": 305, "extra": True}),
        ):
            rejected = await call_tool(client, 16, name, arguments, session_hdrs)
            assert rejected["isError"] is True, (name, arguments)
