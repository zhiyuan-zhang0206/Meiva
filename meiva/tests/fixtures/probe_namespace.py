# meiva:note
# A throwaway `meiva.<name>` namespace for a test that needs the SDK to count or wrap a function it
# controls: a real module on the agent surface (`__all_for_meiva__`), registered under `sys.modules`
# and as an attribute of `meiva`, all undone when the test ends.

import sys
from collections.abc import Callable
from types import ModuleType

import pytest

import meiva


def add_probe_namespace(
    monkeypatch: pytest.MonkeyPatch, name: str, **members: Callable[..., object]
) -> ModuleType:
    module = ModuleType(f"meiva.{name}")
    module.__doc__ = f"A test namespace `{name}`."
    module.__dict__.update(members)
    module.__all_for_meiva__ = list(members)  # pyright: ignore[reportAttributeAccessIssue]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    namespace = vars(meiva)
    monkeypatch.setitem(namespace, name, module)
    monkeypatch.setitem(namespace, "__all_for_meiva__", [*meiva.__all_for_meiva__, name])
    return module
