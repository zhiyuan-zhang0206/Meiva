import json
from uuid import UUID

from ..agent_ref import with_agent_refs

_AGENT = UUID("0190a000-0000-7000-8000-000000000405")


async def _echo(body: bytes) -> tuple[int, bytes, str]:
    return 200, body, "application/json"


async def _resolve(alias: int) -> UUID | None:
    return _AGENT if alias == 405 else None


# meiva:note
# The host resolves an agent number before the route runs, so a client addresses an agent by the
# number it shows without looking it up; a UUID passes through and other routes are untouched.
async def test_agent_numbers_resolve_in_the_host() -> None:
    routes = with_agent_refs(
        {("POST", "/host-local/questions"): _echo, ("POST", "/host-local/roster"): _echo},
        _resolve,
    )
    questions = routes["POST", "/host-local/questions"]
    for ref in ("405", 405):
        status, body, _ = await questions(json.dumps({"agent": ref}).encode())
        assert (status, json.loads(body)) == (200, {"agent": str(_AGENT)})
    by_uuid = json.dumps({"agent": str(_AGENT)}).encode()
    assert (await questions(by_uuid))[1] == by_uuid
    status, _, _ = await questions(json.dumps({"agent": "406"}).encode())
    assert status == 404
    status, _, _ = await questions(b"not json")
    assert status == 400
    untouched = json.dumps({"agent": "405"}).encode()
    assert (await routes["POST", "/host-local/roster"](untouched))[1] == untouched
