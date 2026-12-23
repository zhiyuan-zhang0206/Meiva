# `meiva.help()` renderer unit tests — Python stub format with a leading
# Markdown heading naming the target.
#
# The renderer prints `# <fqn>` followed by Python source-form output:
# modules render as docstring + children entries (functions as
# `def name(sig):` with indented docstring, submodules as
# `from . import name` + orphan docstring, PEP 224 constants as
# `name: type` + orphan docstring). The leading heading is the only
# Markdown; child bodies stay pure stub.

from __future__ import annotations

import contextlib
import inspect
import io
import sys
import textwrap
import types
from typing import cast

import pytest

import meiva
from meiva.sdk_surface.discovery import (
    module_children,
)
from meiva.sdk_surface.help import (
    ModelHelpProfile,
    NotHelpTargetError,
    render,
)
from meiva.support.context import MeivaContext

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


def _fake_module(source: str, name: str = "fakemod") -> types.ModuleType:
    """Build a module whose source is `source` and whose globals reflect
    executing it. `inspect.linecache` is primed so `inspect.getsource(mod)`
    returns `source` verbatim — required by the AST extractors."""
    src = textwrap.dedent(source)
    mod = types.ModuleType(name)
    mod.__file__ = f"<fake:{name}>"
    inspect.linecache.cache[mod.__file__] = (  # type: ignore[attr-defined]
        len(src),
        None,
        src.splitlines(keepends=True),
        mod.__file__,
    )
    sys.modules[name] = mod
    exec(src, mod.__dict__)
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
