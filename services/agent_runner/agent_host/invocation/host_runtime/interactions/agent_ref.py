# meiva:note
# Operator routes take an agent by UUID or by its number (alias). The host resolves the number
# itself, so a client never looks the agent up before it acts. A number the operator roster does
# not list (unknown, or a hidden worker) is a 404; the route itself sees only the UUID.

from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.trust import canonical_json
from base.daemon.health import RouteHandler

from .operator_contracts import JSONAnswer, operator_json

type ResolveAlias = Callable[[int], Awaitable[UUID | None]]

# The operator routes that address an agent by UUID or number.
_AGENT_ROUTES = frozenset(
    f"/host-local/{name}"
    for name in (
        "inbox",
        "turns",
        "cancel",
        "timeline",
        "activity",
        "history",
        "background",
        "questions",
        "answer_questions",
        "steps",
        "reconcile",
        "settle",
    )
)
_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def with_agent_refs(
    routes: Mapping[tuple[str, str], RouteHandler], resolve: ResolveAlias
) -> dict[tuple[str, str], RouteHandler]:
    return {
        key: by_agent_ref(resolve, route) if key[0] == "POST" and key[1] in _AGENT_ROUTES else route
        for key, route in routes.items()
    }


def by_agent_ref(resolve: ResolveAlias, route: RouteHandler) -> RouteHandler:
    async def call(body: bytes) -> JSONAnswer:
        try:
            values = _OBJECT.validate_json(body)
        except ValueError:
            return operator_json(400, {"error": "invalid request payload"})
        alias = _alias(values.get("agent"))
        if alias is None:
            return await route(body)
        agent = await resolve(alias)
        if agent is None:
            return operator_json(404, {"error": "agent number is not in the operator roster"})
        resolved = dict[str, object](values)
        resolved["agent"] = str(agent)
        return await route(canonical_json(resolved))

    return call


def _alias(ref: JsonValue) -> int | None:
    match ref:
        case bool():
            return None
        case int() if ref > 0:
            return ref
        case str() if ref.isascii() and ref.isdecimal() and not ref.startswith("0"):
            return int(ref)
        case _:
            return None
