import json
from uuid import UUID

from ..operator_routing.agent_ref import with_agent_refs

_AGENT = UUID("0190a000-0000-7000-8000-000000000305")


async def _echo(body: bytes) -> tuple[int, bytes, str]:
    return 200, body, "application/json"


async def _resolve(alias: int) -> UUID | None:
    return _AGENT if alias == 405 else None


# meiva:note
# The host resolves an agent number before any operator route runs, so a client addresses an agent
# by the number it shows without looking it up: plain routes, `commands`, and a scoped call together
# with the `values` it carries. A UUID and a body without a numeric agent pass through unchanged.
async def test_agent_numbers_resolve_in_the_host() -> None:
    routes = with_agent_refs(
        {
            ("POST", "/host-local/questions"): _echo,
            ("POST", "/host-local/commands"): _echo,
            ("POST", "/host-local/operator-scoped"): _echo,
        },
        _resolve,
    )
    for path in ("/host-local/questions", "/host-local/commands"):
        for ref in ("405", 405):
            status, body, _ = await routes["POST", path](json.dumps({"agent": ref}).encode())
            assert (status, json.loads(body)) == (200, {"agent": str(_AGENT)})
    scoped = {"action": "timeline", "agent": "405", "generation": 3, "values": {"agent": "405"}}
    _, body, _ = await routes["POST", "/host-local/operator-scoped"](json.dumps(scoped).encode())
    assert json.loads(body) == {
        **scoped,
        "agent": str(_AGENT),
        "values": {"agent": str(_AGENT)},
    }
    questions = routes["POST", "/host-local/questions"]
    for unchanged in (json.dumps({"agent": str(_AGENT)}).encode(), b"{}", b"not json", b"[1]"):
        assert (await questions(unchanged))[1] == unchanged
    status, _, _ = await questions(json.dumps({"agent": "406"}).encode())
    assert status == 404
