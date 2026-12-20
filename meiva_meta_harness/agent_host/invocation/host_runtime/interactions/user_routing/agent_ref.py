# meiva:note
# Every user route takes an agent by UUID or by its number (alias): a JSON body whose `agent`
# is a number, including a scoped call and the `values` it carries, reaches the route with the
# UUID. The host resolves the number itself, so a client never looks the agent up before it acts.
# A number no agent on this host holds is a 404; hidden workers resolve like any other agent. A body
# that is not a JSON object, or has no numeric `agent`, passes through for the route to judge.

from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.daemon.health import RouteHandler
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    AmbiguousAgentAliasError,
    DirectoryUnavailableError,
)
from meiva_meta_harness.cluster.authority.peer_contract.trust import canonical_json

from ...capabilities.user.contracts import JSONAnswer, user_json

type ResolveAlias = Callable[[int], Awaitable[UUID | None]]

_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def with_agent_refs(
    routes: Mapping[tuple[str, str], RouteHandler], resolve: ResolveAlias
) -> dict[tuple[str, str], RouteHandler]:
    return {key: by_agent_ref(resolve, route) for key, route in routes.items()}


def by_agent_ref(resolve: ResolveAlias, route: RouteHandler) -> RouteHandler:
    async def call(body: bytes) -> JSONAnswer:
        try:
            values = _OBJECT.validate_json(body)
        except ValueError:
            return await route(body)
        ref = values.get("agent")
        alias = _alias(ref)
        if alias is None:
            return await route(body)
        try:
            agent = await resolve(alias)
        except AmbiguousAgentAliasError as exc:
            return user_json(409, {"code": "ambiguous_alias", "error": str(exc)})
        except DirectoryUnavailableError as exc:
            return user_json(503, {"error": str(exc)})
        if agent is None:
            return user_json(404, {"error": "no agent holds this number"})
        resolved = dict[str, object](values)
        resolved["agent"] = str(agent)
        scoped = values.get("values")
        if isinstance(scoped, dict) and scoped.get("agent") == ref:
            resolved["values"] = {**scoped, "agent": str(agent)}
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
