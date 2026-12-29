# `meiva.help()` renderer unit tests — Python stub format with a leading
# Markdown heading naming the target.
#
# The renderer prints `# <fqn>` followed by Python source-form output:
# modules render as docstring + children entries (functions as
# `def name(sig):` with indented docstring, submodules as
# `from . import name` + orphan docstring, declared constants as
# `name: type` + orphan docstring). The leading heading is the only
# Markdown; child bodies stay pure stub.

from __future__ import annotations

import contextlib
import io
import sys
import textwrap
import types
from typing import cast

import pytest

import meiva
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.sdk_surface.introspection.discovery import (
    Constant,
    module_children,
)
from meiva.sdk_surface.introspection.help import (
    ModelHelpProfile,
    NotHelpTargetError,
    render,
)

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


def _fake_module(source: str, name: str = "fakemod") -> types.ModuleType:
    """Build a module whose globals reflect executing `source`."""
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    exec(textwrap.dedent(source), mod.__dict__)
    return mod


def _render(target: object, *, compact_classes: bool = False) -> str:
    targets = cast("list[object]", target) if isinstance(target, list) else [target]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        render(*targets, compact_classes=compact_classes, profile=ModelHelpProfile())
    return buf.getvalue()


def test_function_target_renders_heading_then_def_with_signature() -> None:
    # `help(fn)` → `### meiva.X.y` heading (depth = dot count + 1) + `def
    # name(sig):` + indented docstring. The `def` line uses the FQN's terminal
    # segment, not the (possibly wrapped) `__name__` attribute.
    out = _render(meiva.shell.run)
    assert out.startswith("### meiva.shell.run\n\n"), out.splitlines()[0]
    assert "def run(cmd: str" in out
    assert "-> tuple[str, str, int]" in out
    assert "return `(stdout, stderr, returncode)`." in out
    assert "Non-zero exit does not" in out


# meiva:note
# A target `help` cannot document is refused, never repr'd: the object it would print carries
# everything it holds, and a live context carries this process's whole environment. The refusal
# names the shapes that do print, so the caller's next call is right.
def test_help_refuses_a_live_object_instead_of_printing_it() -> None:
    context = MeivaContext(environ={"ANTHROPIC_API_KEY": "sk-CANARY-DO-NOT-LEAK"})
    buf = io.StringIO()

    with (
        contextlib.redirect_stdout(buf),
        pytest.raises(NotHelpTargetError) as refused,
    ):
        render(context, profile=ModelHelpProfile())

    assert buf.getvalue() == ""
    assert "environ=<1 entries>" in repr(context)
    assert "sk-CANARY-DO-NOT-LEAK" not in repr(context)
    assert "sk-CANARY-DO-NOT-LEAK" not in str(refused.value)
    for shape in ("meiva.shell", "meiva.shell.run", "meiva.memory.SHARED_PATH"):
        assert shape in str(refused.value)


def test_module_children_uses_all_whitelist_when_present() -> None:
    mod = _fake_module(
        '''
        """Module."""

        __all_for_meiva__ = ["public"]

        def public() -> None: """yes"""
        def _internal() -> None: """no"""
        def alsohidden() -> None: """no"""
        ''',
        name="t_all_whitelist",
    )
    children = dict(module_children(mod))
    assert "public" in children
    assert "_internal" not in children
    assert "alsohidden" not in children  # not in __all_for_meiva__


# meiva:note
# A constant the module only declares is served by its `__getattr__`; rendering reads the declaration
# and never that lookup, which would need the running agent.
def test_a_declared_constant_renders_its_type_and_text_without_being_looked_up() -> None:
    mod = _fake_module(
        '''
        """Module."""

        from __future__ import annotations

        from typing import Annotated

        __all_for_meiva__ = ["SERVED", "BOUND", "PLAIN"]

        SERVED: Annotated[int | None, "Answered per caller."]
        BOUND: Annotated[list[str], "Set once."] = ["a"]
        PLAIN = 3

        def __getattr__(name: str) -> object:
            if name == "SERVED":
                raise RuntimeError("no agent is bound")
            raise AttributeError(name)
        ''',
        name="t_declared_constants",
    )
    children = dict(module_children(mod))
    assert children == {
        "SERVED": Constant(type_str="int | None", doc="Answered per caller."),
        "BOUND": Constant(type_str="list[str]", doc="Set once."),
        "PLAIN": Constant(type_str="int", doc=""),
    }
    assert 'SERVED: int | None\n"""Answered per caller."""' in _render(mod)
