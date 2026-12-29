"""Children discovery behind the `meiva` SDK surface.

The kind predicates, the `Constant` wrapper, and the module/class child
walkers that power `help()` rendering, SDK-expand discovery, doc linting, and
call counting. `agent_visible_names` is the single source of truth the rest of the
framework imports (`meiva_harness/agent/graph/prompt/system_prompt.py`, `meiva/sdk_surface/lifecycle/members/call_counting.py`,
`scripts/content_lint/lint_doc_symbols.py`). Split out of `meiva/__init__.py`; the package
entry re-exports the names tests and framework code reach as `meiva.<name>`.
"""

import inspect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import ModuleType, SimpleNamespace
from typing import Annotated, ForwardRef, TypeAliasType, get_args, get_origin

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from meiva.sdk_surface.introspection.render.const import (
    is_container as is_container,
)
from meiva.sdk_surface.introspection.render.const import (
    is_documented_const,
)
from meiva.sdk_surface.introspection.render.const import (
    is_namespace as is_namespace,
)
from meiva.sdk_surface.introspection.render.const import (
    is_skill_object as is_skill_object,
)


@dataclass(frozen=True)
class Constant:
    """Module-level constant or declared class field, as the renderer shows it.

    Renderer treats `Constant` instances as a separate child kind: header
    carries the annotation, body the docstring."""

    type_str: str
    doc: str


# ── Children discovery ─────────────────────────────────────────────────────


def children(
    container: object, *, hidden_members: frozenset[str] = frozenset()
) -> list[tuple[str, object]]:
    """Children of a container. `hidden_members` (dotted `meiva` paths, e.g.
    ``meiva.self.attach``) drops those members from a module/namespace render — a
    render parameter, passed down by `help()`; classes and plain namespaces are
    not filtered."""
    if inspect.ismodule(container):
        return _sorted_children(module_children(container, hidden_members=hidden_members))
    if inspect.isclass(container):
        # Class members keep definition order — field order is part of the
        # contract (dataclass rows render in their declared order).
        return _class_children(container)
    if isinstance(container, SimpleNamespace):
        members: dict[str, object] = vars(container)
        return _sorted_children([(n, v) for n, v in members.items() if not n.startswith("_")])
    return []


def _child_group_rank(child: object) -> int:
    """Stub layout group, mirroring Python source convention: imports
    (submodules) first, then constants, then classes, then functions."""
    if inspect.ismodule(child) or isinstance(child, SimpleNamespace):
        return 0
    if isinstance(child, Constant) or is_documented_const(child):
        return 1
    if inspect.isclass(child):
        return 2
    return 3


def _sorted_children(children: list[tuple[str, object]]) -> list[tuple[str, object]]:
    """Deterministic module-stub layout: grouped by kind (`_child_group_rank`),
    alphabetical within each group — instead of whatever order `__all_for_meiva__`
    or `vars()` happens to carry."""
    return sorted(children, key=lambda nc: (_child_group_rank(nc[1]), nc[0]))


def _static_agent_surface(
    container: object, *, resolve_properties: bool = True
) -> list[str] | None:
    """The explicitly-declared agent surface (`__all_for_meiva__`) as a name list,
    or None when the container declares none (`agent_visible_names` raises then).

    Read via `getattr_static` so a dynamically-served member is never
    force-evaluated. The one exception is a `property` surface: `meiva.mcps`'s
    per-server proxy computes its tool list through a `__all_for_meiva__`
    property, so that (and only that) is resolved through normal attribute
    access. Underscore-prefixed names are always dropped, whatever the source,
    so a plugin appending a private helper to `__all_for_meiva__` never leaks into
    the agent's view."""
    surface = object_of(inspect.getattr_static, container, "__all_for_meiva__", None)
    if surface is None:
        return None
    if isinstance(surface, property):
        if not resolve_properties:
            return []
        surface = object_of(getattr, container, "__all_for_meiva__", None)
    if not is_object_list(surface):
        return None
    return [n for n in surface if isinstance(n, str) and not n.startswith("_")]


class UndeclaredSurfaceError(TypeError):
    """A container reached the agent surface without declaring `__all_for_meiva__`."""


def agent_visible_names(container: object, *, resolve_properties: bool = True) -> list[str]:
    """Agent-visible member names of an `meiva` namespace container - the single
    source of truth for `help()` rendering, SDK-expand discovery, doc linting,
    and call-counting instrumentation.

    Every container declares its surface in `__all_for_meiva__` (`_static_agent_surface`): a
    module, a plugin namespace (the installer writes one from the namespace's public vars when
    the plugin declares none) or a dynamic proxy that carries it as a property (`meiva.mcps`,
    `meiva.skills` and its nodes). A container that declares none is a bug in whoever built it,
    so this raises instead of guessing from `dir()` or the module's routines. The dynamic
    sub-namespaces a module serves via `__getattr__` are never listed - MCP server proxies are
    counted at their call funnel, not enumerated here.

    Raises:
        UndeclaredSurfaceError: `container` declares no `__all_for_meiva__` list.
    """
    surface = _static_agent_surface(container, resolve_properties=resolve_properties)
    if surface is None:
        raise UndeclaredSurfaceError(
            f"{getattr(container, '__name__', type(container).__name__)} declares no "
            "__all_for_meiva__ list; every meiva namespace must name its agent-visible members"
        )
    return surface


def module_children(
    mod: ModuleType, *, hidden_members: frozenset[str] = frozenset()
) -> list[tuple[str, object]]:
    """The children named by `mod`'s `__all_for_meiva__` (via `agent_visible_names`, which raises
    when there is none). Any non-callable/non-class/non-module attr is wrapped as `Constant` so the
    renderer can show `## NAME: type` instead of falling back to the underlying class's docstring;
    one the module annotates carries the type and text it declares (`declared_constants`).
    `hidden_members` is the render caller's filter (dotted paths, e.g. ``meiva.self.attach``)."""
    surface = agent_visible_names(mod)
    declared = declared_constants(mod, surface)
    if hidden_members:
        # Dotted member paths (``meiva.self.attach``) passed by the render
        # caller - the member stays in the surface list (plugin members,
        # SDK-disable, doc linting all keep working) but never renders.
        prefix = f"{mod.__name__}."
        surface = [name for name in surface if f"{prefix}{name}" not in hidden_members]
    return [
        (name, child)
        for name in surface
        if (child := _resolve_child(mod, name, declared)) is not None
    ]


def declared_constants(mod: ModuleType, surface: Sequence[str]) -> dict[str, Constant]:
    """The constants of `surface` that `mod` annotates, `NAME: Annotated[type, "text"]`.

    The text is the annotation's first string; a plain `NAME: type` has none."""
    annotations: dict[str, object] = inspect.get_annotations(mod)
    if not any(name in annotations for name in surface):
        return {}
    evaluated: dict[str, object] = inspect.get_annotations(mod, eval_str=True)
    return {name: _declared_constant(evaluated[name]) for name in surface if name in evaluated}


def _declared_constant(annotation: object) -> Constant:
    parts: list[object] = [annotation]
    if get_origin(annotation) is Annotated:
        parts = list(get_args(annotation))
    declared, *texts = parts
    doc = next((text for text in texts if isinstance(text, str)), "")
    return Constant(type_str=_type_text(declared), doc=inspect.cleandoc(doc))


def _is_routine_or_class(attr: object) -> bool:
    """True when `attr` is a function or a class."""
    return inspect.isfunction(attr) or inspect.isclass(attr)


def _resolve_child(mod: ModuleType, name: str, declared: Mapping[str, Constant]) -> object:
    """Build a child entry for `name` from `mod`'s `__all_for_meiva__`.

    Functions / classes / modules and `meiva.const()`-wrapped values pass
    through; a remaining non-callable attr is the `Constant` the module
    declares, or one of its value's type. A declared constant the module binds
    no value to is served by its `__getattr__`, and renders without that lookup."""
    if name in declared and name not in vars(mod):
        return declared[name]
    attr = object_of(getattr, mod, name, None)
    if is_container(attr) or inspect.isroutine(attr) or is_documented_const(attr):
        return attr
    if name in declared:
        return declared[name]
    return None if attr is None else Constant(type_str=type(attr).__name__, doc="")


def _class_children(cls: type) -> list[tuple[str, object]]:
    """Public surface of a class, in source-reading order: declared fields
    first (e.g. dataclass attributes — annotation order is `__init__` order),
    then methods / nested classes. Fields wrap as `Constant` so the renderer
    emits `name: type`; inherited-from-object members don't count."""
    annotations: dict[str, object] = inspect.get_annotations(cls)
    module = inspect.getmodule(cls)
    namespace: Mapping[str, object] = {} if module is None else vars(module)
    result: list[tuple[str, object]] = [
        _annotation_field(name, _expand_type_alias(ann, namespace))
        for name, ann in annotations.items()
        if not name.startswith("_")
    ]
    result.extend(_method_children(cls))
    return result


def _expand_type_alias(ann: object, namespace: Mapping[str, object]) -> object:
    """Show the referenced PEP 695 type alias value, not its internal name."""
    if isinstance(ann, str) and ann.isidentifier():
        ann = namespace.get(ann, ann)
    if isinstance(ann, TypeAliasType):
        return str(object_of(getattr, ann, "__value__")).replace("typing.", "")
    return ann


def _annotation_field(name: str, ann: object) -> tuple[str, Constant]:
    """A declared field as a `Constant` child. `inspect.get_annotations`
    returns only the class's own annotations, in definition order. Under
    `from __future__ import annotations` they are strings; otherwise real
    types — take the display name either way. A `NamedTuple` turns its string
    annotations into `ForwardRef`s, so unwrap those to the source text."""
    return (name, Constant(type_str=_type_text(ann), doc=""))


def _type_text(ann: object) -> str:
    """The display name of an annotation, whether source text or a real type."""
    if isinstance(ann, ForwardRef):
        return ann.__forward_arg__
    if isinstance(ann, str):
        return ann
    return ann.__name__ if isinstance(ann, type) else str(ann)


def _method_children(cls: type) -> list[tuple[str, object]]:
    """Methods / nested classes of a class, in sorted name order."""
    members: Mapping[str, object] = dict(vars(cls))
    return [
        (name, members[name])
        for name in sorted(members)
        if not name.startswith("_") and _is_routine_or_class(members[name])
    ]
