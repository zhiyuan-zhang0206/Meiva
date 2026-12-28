# meiva:note
# What the shared Chrome refuses, because it would disturb the user or leave the one signed-in
# profile: the calls are absent from the published catalog and fail with what to do instead.
# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from __future__ import annotations

from mcp import types

from base.host.boundary.json_values import is_object_dict, is_object_list

_REFUSED_TOOLS = {
    "resize_page": "it resizes the user's window; use `emulate` with `viewport` instead",
}
_REFUSED_ARGUMENTS = {
    ("new_page", "isolatedContext"): "use a headless browser for isolated or signed-out pages",
    ("new_page", "background"): "new pages open in the background; drop the argument",
    ("select_page", "bringToFront"): "it takes focus from the user; select the page without it",
}


def require_allowed(name: str, args: dict[str, object]) -> None:
    """Raise for a tool or argument the shared Chrome refuses."""
    if reason := _REFUSED_TOOLS.get(name):
        raise ValueError(f"browser tool {name!r} is not available on the shared Chrome: {reason}")
    for argument in sorted(args):
        if reason := _REFUSED_ARGUMENTS.get((name, argument)):
            raise ValueError(
                f"browser tool {name!r} does not take {argument!r} on the shared Chrome: {reason}"
            )


def shared_catalog(tools: list[types.Tool]) -> list[types.Tool]:
    """The upstream catalog without what the shared Chrome refuses."""
    return [_without_refused_arguments(t) for t in tools if t.name not in _REFUSED_TOOLS]


def _without_refused_arguments(tool: types.Tool) -> types.Tool:
    refused = {argument for name, argument in _REFUSED_ARGUMENTS if name == tool.name}
    properties: object = tool.input_schema.get("properties")
    if not refused or not is_object_dict(properties):
        return tool
    schema = {
        **tool.input_schema,
        "properties": {k: v for k, v in properties.items() if k not in refused},
    }
    required: object = tool.input_schema.get("required")
    if is_object_list(required):
        schema["required"] = [field for field in required if field not in refused]
    return tool.model_copy(update={"input_schema": schema})
