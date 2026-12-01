"""The `meiva.help()` renderer and exec-sandbox builtin help routing.

`help()` plus the whole render pipeline (target dispatch, stub formatters,
signature/docstring cleaning), plus the predicate and callable shim that route
builtin `help(meiva.*)` calls through that renderer. The package entry re-exports
`help` and the `_format_*` helpers tests reach directly, so `import meiva;
meiva.help(...)` is unchanged. Children discovery lives in
`meiva/sdk_surface/discovery.py`; this module imports it (one-way — discovery never
imports help).
"""
# meiva:note
# `meiva.help` itself is defined in the package root, and it is the door: it resolves what this
# process runs as (the bound context's harness and SDK capture handle, the catalog and the model
# setting) and hands the result here as a profile. This module reads neither, so it stays strict;
# `ModelHelpProfile.for_process` decides what the facts mean, and `HelpRouter` renders through
# whichever public entry the caller injected.

import dataclasses as _dataclasses
import enum as _enum
import inspect
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TypeGuard

from base.api_contracts.agent_contract import Harness
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.catalog import ModelCatalog
from meiva.sdk_surface import meiva_module

from .discovery import (
    Constant,
    agent_visible_names,
    children,
    is_container,
    is_namespace,
    is_skill_object,
)
from .pure.media.attach.attach_model import media_gated_members, running_model
from .pure.render.const import (
    format_docstring as format_docstring,
)
from .pure.render.const import (
    is_documented_const,
)
from .pure.render.hidden import (
    HARNESS_HIDDEN_SELF_MEMBERS,
    NON_SDK_DELIVERY_HIDDEN_UI_MEMBERS,
    delivery_hidden_members,
)
from .pure.render.signature import format_signature as format_signature


@_dataclasses.dataclass(frozen=True)
class _Render:
    """The render parameters `help()` passes down the pipeline.

    - compact_classes: render classes as name + docstring + field annotations,
      skipping methods and nested classes (`_format_class_stub`); fields stay so
      the agent sees attribute names, and the full contract (methods) is one
      `help(meiva.X.ClassName)` away. The system prompt builder sets this for its
      expand section; on-demand `help(meiva.X)` keeps the full form.
    - hidden_members: dotted `meiva` paths that must not render (e.g.
      ``meiva.self.attach`` for a text-only model, user ruling 2026-08-28). The
      member stays in the surface list (plugin members, SDK-disable, doc linting
      all keep working) but never renders.
    """

    compact_classes: bool = False
    hidden_members: frozenset[str] = frozenset()
    # meiva:note
    # Which declared documentation variant this render reads (`doc_variants`); None renders
    # every target's own docstring as written.
    doc_style: str | None = None


_DEFAULT_RENDER = _Render()

_HARNESS_SELF_SUMMARY = "Your own runtime: AGENT_ID, MACHINE_SPEC."
_NON_SDK_UI_SUMMARY = "User questioning namespace — ask questions."

# meiva:note
# What a model reads of the SDK — which members and in which words — is declared on its
# `ModelSpec`; this module only resolves it. The two lookups below are the whole coupling.
# meiva:link docs/decisions/agents/context/2026-10-18-per-model-sdk-help.md
VARIANT_ATTR = "__meiva_doc_variants__"

# meiva:note
# Declare alternative help texts for one SDK target, keyed by style name. The target keeps its
# docstring as the default contract; a model whose `ModelSpec.sdk_doc_style` names a key reads
# that text instead. Use it when two models must read different text for the same member, not
# to restate one fact twice: every variant is a complete contract, and agent_docstrings.py
# holds it to the docstring rules.
# meiva:link docs/decisions/agents/context/2026-10-18-per-model-sdk-help.md


def doc_variants[T](**texts: str) -> Callable[[T], T]:
    def attach(target: T) -> T:
        setattr(target, VARIANT_ATTR, dict(texts))
        return target

    return attach


# meiva:note
# The member map of a function or class — its `__dict__`, a dict for a function and a read-only
# `mappingproxy` for a class, which a `dict` test would refuse.
def _is_member_map(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, Mapping)


def _variant_text(obj: object, style: str | None) -> str | None:
    if not style:
        return None
    holder = object_of(getattr, obj, "__dict__", {})
    if not _is_member_map(holder):
        return None
    texts = holder.get(VARIANT_ATTR)
    if not is_object_dict(texts):
        return None
    text = texts.get(style)
    return text if isinstance(text, str) and text else None


def _doc_for(obj: object, own_doc: str | None, render: "_Render") -> str | None:
    if inspect.ismodule(obj):
        mod_name = getattr(obj, "__name__", None)
        if mod_name == "meiva.self" and render.hidden_members >= HARNESS_HIDDEN_SELF_MEMBERS:
            return _HARNESS_SELF_SUMMARY
        if mod_name == "meiva.ui" and render.hidden_members >= NON_SDK_DELIVERY_HIDDEN_UI_MEMBERS:
            return _NON_SDK_UI_SUMMARY
    variant = _variant_text(obj, render.doc_style)
    return variant if variant is not None else own_doc


# meiva:note
# What one model sees of the SDK: the members help omits, and the text style it reads.
# `hidden_members` merges the capability gate (a text-only model cannot attach media, and an
# external harness cannot compact, restart, or attach media) with the model's own
# `ModelSpec.sdk_hidden_members`; the prompt's SDK reference and an exec turn's `meiva.help()`
# both build this value, so the two paths cannot disagree.
@_dataclasses.dataclass(frozen=True)
class ModelHelpProfile:
    hidden_members: frozenset[str] = frozenset()
    doc_style: str | None = None

    # meiva:note
    # The profile a given model's agent reads, built from the catalog row that model's
    # provider declares.
    @classmethod
    def for_model(
        cls,
        model: str,
        *,
        catalog: ModelCatalog,
        harness: Harness = Harness.MEIVA,
        user_delivery_mode: str | None = None,
    ) -> "ModelHelpProfile":
        spec = catalog.models.get(model)
        declared: frozenset[str] = spec.sdk_hidden_members if spec is not None else frozenset()
        style = None if spec is None else spec.sdk_doc_style
        harness_hidden = (
            HARNESS_HIDDEN_SELF_MEMBERS if harness is not Harness.MEIVA else frozenset[str]()
        )
        delivery_hidden = delivery_hidden_members(user_delivery_mode)
        return cls(
            hidden_members=(
                media_gated_members(model, catalog=catalog)
                | declared
                | harness_hidden
                | delivery_hidden
            ),
            doc_style=style if isinstance(style, str) and style else None,
        )

    # meiva:note
    # The profile of a process that reports this harness, model and user-delivery mode. Reading
    # those facts is the caller's job (`help_entry.current_profile`); what they mean is decided
    # here: an SDK capture handle under the native harness is an external attach too, a process
    # that cannot name its model hides the harness-gated and delivery-gated members rather than
    # guessing one, and no facts at all is the empty profile a bare `import meiva` sees.
    @classmethod
    def for_process(
        cls,
        *,
        harness: Harness,
        external_attach: bool,
        model_setting: str | None,
        catalog: ModelCatalog | None,
        user_delivery_mode: str | None = None,
    ) -> "ModelHelpProfile":
        is_external = external_attach or harness is not Harness.MEIVA
        delivery_hidden = delivery_hidden_members(user_delivery_mode)
        if model_setting is None or catalog is None:
            harness_hidden = HARNESS_HIDDEN_SELF_MEMBERS if is_external else frozenset[str]()
            return cls(hidden_members=harness_hidden | delivery_hidden)
        resolved = (
            harness
            if harness is not Harness.MEIVA
            else (Harness.CLAUDE_CODE if is_external else Harness.MEIVA)
        )
        return cls.for_model(
            running_model(model_setting, catalog=catalog),
            catalog=catalog,
            harness=resolved,
            user_delivery_mode=user_delivery_mode,
        )


# meiva:note
# True when `help()` has documentation to print for `obj`: a module, class or namespace, a
# routine, or a documented constant — exactly the three kinds the target dispatch renders.
# Everything else (an instance, a plain value) has none, and `help()` refuses it rather than
# printing the object, whose repr carries every value it holds (a live context carries this
# process's whole environment).
def is_documentable_target(obj: object) -> bool:
    return is_container(obj) or inspect.isroutine(obj) or is_documented_const(obj)


# meiva:note
# Why `meiva.help()` must raise, and must keep raising, on a target it cannot document: the
# fallback is the convenient answer, and it was the code until 2026-11-02, when `repr(target)`
# printed the live context whole and with it every provider key in this process. An object's repr
# carries what the object holds, so a fallback turns every future mistyped target into a credential
# leak; the error costs the caller one corrected call and names what does have documentation.
class NotHelpTargetError(TypeError): ...


# meiva:note
# The refusal names the shapes that do have documentation (a namespace, a routine or class, a
# documented constant), so the caller's next call is right instead of a retry of the same typo.
def _not_a_target(target: object) -> NotHelpTargetError:
    return NotHelpTargetError(
        f"meiva.help() documents SDK targets and {type(target).__name__} is not one. Pass a "
        "meiva module or namespace (meiva.shell), a routine or class it exposes "
        "(meiva.shell.run, meiva.self.MachineSpec), or a documented constant "
        "(meiva.memory.SHARED_PATH). An instance or a plain value has no documentation to print, and "
        "printing it would show every value it holds."
    )


# meiva:note
# The render entry every caller uses, `meiva.help` included. The profile is required: what a
# process runs as is a fact its door reads (`help_entry.current_profile`), and an empty profile
# renders the surface model-independently, which is what the static overview wants. Every target
# is checked before anything prints, so a refused call leaves no half-written output behind.
def render(
    *targets: object,
    compact_classes: bool = False,
    profile: ModelHelpProfile,
) -> None:
    _meiva = meiva_module()

    render = _Render(
        compact_classes=compact_classes,
        hidden_members=profile.hidden_members,
        doc_style=profile.doc_style,
    )
    if not targets:
        targets = (_meiva,)
    for target in targets:
        if not is_documentable_target(target):
            raise _not_a_target(target)
    for i, target in enumerate(targets):
        if i > 0:
            print()
        _print_target(target, render)


def is_meiva_target(obj: object) -> bool:
    """True for an Meiva module or agent-visible Meiva routine/class binding.

    The module-name fast path treats an object's `__module__` value as a trusted
    identity boundary when it is `meiva` or begins with `meiva.`.
    """
    _meiva = meiva_module()

    if obj is _meiva:
        return True
    if inspect.ismodule(obj):
        return _is_meiva_module_name(getattr(obj, "__name__", None))
    if not (inspect.isroutine(obj) or inspect.isclass(obj)):
        return False
    if _is_meiva_module_name(getattr(obj, "__module__", None)):
        return True
    return _search_meiva_for_binding(obj) is not None


def _is_meiva_module_name(name: object) -> bool:
    return isinstance(name, str) and (name == "meiva" or name.startswith("meiva."))


class HelpRouter:
    """Route Meiva targets to curated SDK help without changing builtin help."""

    # meiva:note
    # `meiva_help` is `meiva.help` itself, injected rather than imported: that public entry is the
    # door that knows what this process runs as, and this strict module must not reach for it.
    def __init__(
        self,
        original_help: Callable[..., object],
        *,
        meiva_help: Callable[[object], None],
    ) -> None:
        self._original_help = original_help
        self._meiva_help = meiva_help

    def __call__(self, *args: object, **kwds: object) -> object:
        if not args or kwds:
            return self._original_help(*args, **kwds)
        for index, target in enumerate(args):
            if index:
                print()
            if is_meiva_target(target):
                self._meiva_help(target)
            else:
                _ = self._original_help(target)
        return None


# ── Target dispatch ─────────────────────────────────────────────────────────
#
# Render format = Python stub. Module target renders as module-level source
# (docstring + children); function target renders as
# `def name(sig): """doc"""`; submodule child renders as `from . import name`
# + orphan docstring. No Markdown headings; the agent gets what it would
# see in source — same shape as training distribution.


def _print_target(target: object, render: _Render = _DEFAULT_RENDER) -> None:
    fqn = _resolve_fqn(target)
    heading = f"{'#' * _heading_depth(fqn)} {fqn}"
    body = _target_body(target, fqn, render)
    if body:
        print(f"{heading}\n\n{body}")
    else:
        print(heading)


def _target_body(target: object, fqn: str, render: _Render = _DEFAULT_RENDER) -> str:
    """Render the body under the heading for a help() target."""
    if is_container(target):
        # meiva:note
        # A top-level module target (the root `meiva`, heading depth 1) shows its
        # own docstring; a nested submodule target (meiva.X, depth >= 2) drops it
        # — its description is already shown where its parent lists it.
        # Skill proxies/namespaces always show their own doc (description + path,
        # never the SKILL.md body), regardless of depth.
        include_doc = (_heading_depth(fqn) == 1) or is_skill_object(target)
        return _format_module_stub(target, include_own_doc=include_doc, render=render)
    if inspect.isroutine(target):
        # The FQN tail is the `def name` identifier — if target is a
        # plugin-wrapped function, its `__name__` may still be the wrapper's
        # internal symbol (e.g. `_wrapped_read`); directly splitting the FQN
        # to get `read` always matches the heading.
        terminal = fqn.rsplit(".", 1)[-1] if "." in fqn else fqn
        return _format_function_stub(terminal, target)
    if is_documented_const(target):
        return format_documented_const_stub(_resolve_const_name(target), target)
    raise _not_a_target(target)


def _heading_depth(fqn: str) -> int:
    """Markdown heading depth from FQN: `meiva` → 1, `meiva.X` → 2, ..."""
    # Non-`meiva.*` FQN (e.g. fake test modules, unresolved repr): default to H1.
    if fqn != "meiva" and not fqn.startswith("meiva."):
        return 1
    return fqn.count(".") + 1


def _resolve_fqn(target: object) -> str:
    """Resolve a target's FQN for the heading: `meiva` / `meiva.X` / `meiva.X.y`.

    For container targets (modules / SimpleNamespace plugin namespaces), the
    name is read from `_qualname` (set by the SDK install) or `__name__`.
    For element targets (functions), `__module__ + . + __name__` works for
    unwrapped SDK functions; wrapped functions whose `__module__` points back
    to the wrapping plugin are resolved by searching `meiva.*` for the binding.
    """
    _meiva = meiva_module()

    if target is _meiva:
        return "meiva"
    if is_container(target):
        return _container_fqn(target)
    if inspect.isroutine(target):
        return _element_fqn(target)
    if is_documented_const(target):
        return _resolve_const_name(target)
    raise _not_a_target(target)


def _container_fqn(target: object) -> str:
    """FQN of a container target: `_qualname` when present (plugin namespaces
    register it), else `__name__`, else `?`."""
    qn = getattr(target, "_qualname", None)
    if isinstance(qn, str) and qn:
        return qn
    name = getattr(target, "__name__", None)
    return name if isinstance(name, str) else "?"


def _element_fqn(target: object) -> str:
    """FQN of a function target.

    A wrapped function whose `__module__` points back at its wrapping plugin
    is resolved by searching `meiva.*` for the binding; the module-qualified
    name is the fallback when the search finds nothing."""
    mod_name = getattr(target, "__module__", "") or ""
    fn_name = getattr(target, "__name__", "?")
    if mod_name == "meiva" or mod_name.startswith("meiva."):
        return f"{mod_name}.{fn_name}"
    found = _search_meiva_for_binding(target)
    if found is not None:
        return found
    return f"{mod_name}.{fn_name}" if mod_name else fn_name


def _search_meiva_for_binding(target: object) -> str | None:
    """Search agent-visible `meiva.*` namespaces for a binding that IS `target`.

    Returns the `meiva.<sub>.<attr>` form; submodule prefix prefers the
    submodule's `_qualname` (plugin namespaces register that) so the heading
    reflects the agent-facing name rather than the internal module path.
    """
    _meiva = meiva_module()

    for mod_name in agent_visible_names(_meiva):
        mod = getattr(_meiva, mod_name, None)
        if not is_namespace(mod):
            continue
        binding = _find_agent_visible_binding(mod, mod_name, target)
        if binding is not None:
            return binding
    return None


def _find_agent_visible_binding(
    mod: ModuleType | SimpleNamespace, mod_name: str, target: object
) -> str | None:
    """Search one namespace's agent-visible bindings for `target` identity.

    The submodule prefix prefers the namespace's `_qualname` (plugin
    namespaces register that) so the heading reflects the agent-facing name
    rather than the internal module path."""
    members: dict[str, object] = vars(mod)
    for attr_name in agent_visible_names(mod):
        attr_value = members.get(attr_name)
        if attr_value is target and (inspect.isroutine(attr_value) or inspect.isclass(attr_value)):
            prefix = getattr(mod, "_qualname", f"meiva.{mod_name}")
            return f"{prefix}.{attr_name}"
    return None


def _format_module_stub(
    mod: object, *, include_own_doc: bool = True, render: _Render = _DEFAULT_RENDER
) -> str:
    # Module → Python source stub: optional own docstring + each child as a
    # source-form entry. Children dispatch by kind:
    #   - function   → `def name(sig): "..."`
    #   - submodule  → `from . import name` + orphan docstring
    #   - PEP 224 constant → `name: type` + orphan docstring
    #   - meiva.const() value → `name: type = value` + orphan docstring
    #   - class      → `class name:` + indented docstring (methods not recursed)
    #
    # include_own_doc=False drops the module's own top docstring. A nested
    # submodule target (help(meiva.X)) sets this: helping it already lists every
    # member with docstring + signature, and the module's own description is
    # already shown where its parent lists it as a child (see
    # _format_submodule_ref). Only a top-level target (the root `meiva`) keeps its
    # own docstring — it has no parent listing to carry it.
    pieces: list[str] = []
    doc = _doc_for(mod, inspect.getdoc(mod), render)
    if doc and include_own_doc:
        if is_skill_object(mod):
            pieces.append(doc)
        else:
            pieces.append(format_docstring(doc, indent=""))
    for name, child in _skill_aware_children(mod, render):
        pieces.append(_format_child(name, child, render))
    return "\n\n".join(pieces)


# meiva:note
# `children(mod)`, with a skills container's walk kept index-safe.
#
#     Listing the children of `meiva.skills` (or of a skill namespace node) resolves
#     every node underneath it through the same accessor a deliberate
#     `meiva.skills.<name>` takes — but only to print each one's heading and
#     description and path, never a body. Resolution records no `skill_invoked`
#     attribution at all: the signal fires on a `meiva.files.read` of a SKILL.md
#     (`record_skill_invoked_by_path`), and this walk reads only frontmatter `_description`s.
#
#     The module is looked up through `globals()` rather than the bound name:
#     `MEIVA_SDK_DISABLE=skills` deletes that global, and help() must keep rendering
#     every other namespace on a cluster that runs without the skills surface.
def _skill_aware_children(
    mod: object, render: _Render = _DEFAULT_RENDER
) -> list[tuple[str, object]]:
    return children(mod, hidden_members=render.hidden_members)


def _format_child(name: str, child: object, render: _Render = _DEFAULT_RENDER) -> str:
    formatter = _child_formatter(child)
    if formatter is None:
        return f"# {name}: {type(child).__name__}"
    if formatter is _format_class_stub:
        # The class formatter is the one that reads the render parameters
        # (compact classes; the recursion into nested members).
        if not inspect.isclass(child):
            raise TypeError(
                f"{name} was classified as a class but is a {type(child).__name__}; "
                "the surface changed between classification and rendering"
            )
        return _format_class_stub(name, child, render)
    if formatter is _format_function_stub or formatter is _format_submodule_ref:
        # meiva:note
        # Both read the render's `doc_style` to pick a declared variant.
        return formatter(name, child, render)
    return formatter(name, child)


def _child_formatter(child: object) -> Callable[..., str] | None:
    """Pick the stub formatter for a child entry by its kind, or None for
    an unrenderable value (falls back to a comment line)."""
    if is_skill_object(child):
        return _format_skill_child
    if inspect.isroutine(child):
        return _format_function_stub
    if is_namespace(child):
        return _format_submodule_ref
    if is_documented_const(child):
        return format_documented_const_stub
    if isinstance(child, Constant):
        return _format_pep224_const
    if inspect.isclass(child):
        return _format_class_stub
    return None


def _format_function_stub(name: str, fn: object, render: _Render = _DEFAULT_RENDER) -> str:
    sig = format_signature(fn)
    doc = _doc_for(fn, inspect.getdoc(fn), render)
    if not doc:
        return f"def {name}{sig}: ..."
    return f"def {name}{sig}:\n{format_docstring(doc, indent='    ')}"


def _format_submodule_ref(name: str, mod: object, render: _Render = _DEFAULT_RENDER) -> str:
    """Submodule child: `from . import name` + module's full docstring as orphan."""
    lines = [f"from . import {name}"]
    doc = _doc_for(mod, inspect.getdoc(mod), render)
    if doc:
        lines.append(format_docstring(doc, indent=""))
    return "\n".join(lines)


# meiva:note
# Skill child: a Markdown heading at the child's own FQN depth (the same
#     depth rule every other heading follows), then the description and the `Path:` line
#     (the SKILL.md file to read, or the folder of a bare namespace).
#
#     The heading spells the loadable path (`meiva.skills.web_ai.deep_research`), so
#     it pastes straight into `meiva.help(...)`; its segment count decides the level.
#
#     The description is ``_description`` (frontmatter, or the first line of an INDEX.md);
#     a bare folder has none.
def _format_skill_child(name: str, child: object) -> str:
    fqn = getattr(child, "__name__", None) or name
    heading = f"{'#' * _heading_depth(fqn)} {fqn}"
    path = getattr(child, "_file", None)
    subskills = getattr(child, "_subskill_count", 0)
    subskills_line = (
        f"Sub-skills: {subskills} (inspect with meiva.help({fqn}))"
        if isinstance(subskills, int) and subskills > 0
        else None
    )
    return "\n\n".join(
        part
        for part in (
            heading,
            getattr(child, "_description", None),
            path and f"Path: {path}",
            subskills_line,
        )
        if part
    )


def _format_pep224_const(name: str, const: "Constant") -> str:
    annotation = f": {const.type_str}" if const.type_str else ""
    lines = [f"{name}{annotation}"]
    if const.doc:
        lines.append(format_docstring(const.doc, indent=""))
    return "\n".join(lines)


def format_documented_const_stub(name: str, const: object) -> str:
    """`meiva.const()`-wrapped value: `name: BaseType = value` + docstring.

    A multi-line string constant (e.g. a skill body) renders as a triple-quoted
    block with its docstring as a lead-in, rather than a single `name: T = <...
    thousands of chars on one line>` assignment that reads as a stiff statement.
    """
    base = type(const).__bases__[0]
    value = _home_relative(str(const)) if isinstance(const, Path) else str(const)
    doc = format_docstring(const.__doc__, indent="") if const.__doc__ else None
    if isinstance(const, str) and "\n" in value:
        return _format_multiline_const_block(name, base, value, doc)
    lines = [f"{name}: {base.__name__} = {value}"]
    if doc:
        lines.append(doc)
    return "\n".join(lines)


def _home_relative(value: str) -> str:
    """Render a path under the home directory `~`-relative: shorter, stable
    across machines, and the agent passes it back unexpanded just fine."""
    home = str(Path.home())
    if value.startswith(home + "/"):
        return "~" + value[len(home) :]
    return value


def _format_multiline_const_block(name: str, base: type, value: str, doc: str | None) -> str:
    """Render a multi-line string constant as a triple-quoted block with its
    docstring as a lead-in, rather than a single `name: T = <thousands of
    chars>` assignment."""
    triple = '"""' if '"""' not in value else "'''"
    block = f"{name}: {base.__name__} = {triple}\n{value}\n{triple}"
    return f"{doc}\n{block}" if doc else block


def _format_class_stub(name: str, cls: type, render: _Render = _DEFAULT_RENDER) -> str:
    # Class child: `class name(Bases):` + indented docstring + indented members
    # (fields as `name: type`, methods as `def name(sig): doc`), the same
    # expansion functions get. Bases are shown (minus object) so an exception's
    # place in its hierarchy is visible without a docstring restating it. The
    # docstring must be the class's OWN — inspect.getdoc() walks the MRO and
    # would render Exception's built-in doc for a deliberately doc-less class.
    head = _class_head(name, cls)
    parts = _class_doc_parts(name, cls, render)
    members = _enum_members(cls)
    if members is not None:
        # Enum members are the contract (legal values) — always keep them.
        parts.extend(_enum_member_line(member) for member in members)
    else:
        # Compact mode keeps field annotations (Constant children) so the
        # agent sees attribute names, but drops methods and nested classes.
        parts.extend(_format_class_members(cls, render))
    if not parts:
        return f"{head} ..."
    return f"{head}\n" + "\n".join(parts)


# meiva:note
# The members of `cls` when it is an Enum, whose values are the contract the stub documents; None
# for any other class, so the caller keeps the class itself un-narrowed for the member walk.
def _enum_members(cls: type) -> list[_enum.Enum] | None:
    if not issubclass(cls, _enum.Enum):
        return None
    return list(cls)


# meiva:note
# One enum member as the stub shows it. `Enum.value` is declared `Any` in the typeshed, so the value
# is read as `object` and rendered rather than bound to an unchecked name.
def _enum_member_line(member: _enum.Enum) -> str:
    return f"    {member.name} = {object_of(getattr, member, 'value')!r}"


def _class_head(name: str, cls: type) -> str:
    """Class header line: `class name(Bases):` (object base omitted)."""
    bases = ", ".join(b.__name__ for b in cls.__bases__ if b is not object)
    return f"class {name}({bases}):" if bases else f"class {name}:"


# meiva:note
# The class's OWN docstring as rendered parts: inspect.getdoc() walks the MRO and would render
# Exception's built-in doc for a deliberately doc-less class, so read `vars(cls)['__doc__']`
# instead. A variant declared for this render's style replaces it.
def _class_doc_parts(name: str, cls: type, render: _Render = _DEFAULT_RENDER) -> list[str]:
    variant = _variant_text(cls, render.doc_style)
    own_doc = variant if variant is not None else vars(cls).get("__doc__")
    # A docstring-less dataclass gets an auto-synthesized __doc__ of the form
    # "Name(field: type, ...)" — pure signature noise, not documentation.
    if _is_synthesized_dataclass_doc(name, cls, own_doc):
        return []
    if not isinstance(own_doc, str) or not own_doc:
        return []
    return [format_docstring(inspect.cleandoc(own_doc), indent="    ")]


def _is_synthesized_dataclass_doc(name: str, cls: type, own_doc: object) -> bool:
    """True when `own_doc` is the auto-synthesized dataclass signature doc."""
    return (
        isinstance(own_doc, str)
        and bool(own_doc)
        and _dataclasses.is_dataclass(cls)
        and own_doc.startswith(f"{name}(")
    )


def _format_class_members(cls: type, render: _Render = _DEFAULT_RENDER) -> list[str]:
    """Indented member entries of a class, honoring compact mode: field
    annotations (Constant children) stay, methods and nested classes drop."""
    parts: list[str] = []
    for child_name, child in children(cls):
        if render.compact_classes and not isinstance(child, Constant):
            continue
        parts.append(_indent(_format_child(child_name, child, render), "    "))
    return parts


def _indent(text: str, prefix: str) -> str:
    """Prefix every non-empty line of `text` with `prefix`."""
    return "\n".join(f"{prefix}{line}" if line else "" for line in text.split("\n"))


def _resolve_const_name(const: object) -> str:
    """Best-effort name for a standalone documented-const target."""
    name = getattr(const, "__qualname__", None) or getattr(const, "__name__", None)
    return name if isinstance(name, str) else "value"
