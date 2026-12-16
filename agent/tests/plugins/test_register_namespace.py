# meiva:note
# Guard for the namespace install primitives (`meiva.sdk_surface.plugins`).
#
# A plugin declares `SdkNamespace` values; `meiva.sdk_surface.install` applies
# each through `install_namespace`, which attaches to the `meiva` module and
# returns the record that `uninstall` reverses. These tests drive
# the primitives directly (one declaration, one reversal) so a failure points at the primitive;
# the whole-registry behavior (rollback, ordering, uninstall) is in
# `meiva/tests/namespaces/sdk_surface/test_install.py`.
#
# Coverage matrix: - attach + __all_for_meiva__ + help(meiva) visible (ModuleType and
# SimpleNamespace equivalent) - Exception hierarchy (InvalidName / InvalidModule /
# FrameworkConflict / PluginConflict all under RegisterNamespaceError, mutually exclusive) -
# Module type validation (int/None/str -> InvalidNamespaceModuleError, fail-fast) - Name
# validation (invalid identifier / underscore prefix, raise separately) - Name collision
# (framework built-in / top-level attr served by __getattr__ like GATEWAY_URL / a name an earlier
# plugin already holds) - undo + reinstall scenario (cleans up, leaves the framework untouched,
# the name is reusable) - sys.modules['meiva'] consistency - `import meiva.<name>` / `from meiva
# import <name>` resolve through sys.modules (ModuleType and SimpleNamespace equivalent; the
# undo drops the entry again)


import io
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import redirect_stdout
from importlib import import_module
from types import ModuleType, SimpleNamespace

import pytest

import meiva
from base.host.boundary.untyped import object_mapping, object_of
from meiva.sdk_surface import plugins
from meiva.sdk_surface.installation import NamespaceAdded

PLUGIN = "test-plugin"


# meiva:note
# Installs through the primitives and keeps every record so teardown can reverse them.
class _Installer:
    def __init__(self) -> None:
        self.applied: list[NamespaceAdded] = []

    def namespace(
        self, name: str, module: object, taken: Mapping[str, str] | None = None
    ) -> NamespaceAdded:
        added = plugins.install_namespace(PLUGIN, name, module, {} if taken is None else taken)
        self.applied.append(added)
        return added

    def undo(self, added: NamespaceAdded) -> None:
        plugins.uninstall(added)


@pytest.fixture(autouse=True)
def installer() -> Iterator[_Installer]:
    """Reverse everything a test installed (newest first), so the meiva surface (package attrs,
    `__all_for_meiva__`, sys.modules aliases) matches its pre-test state after completion. Every
    reversal is safe to run again, so a test may reverse its own record too."""
    inst = _Installer()
    yield inst
    while inst.applied:
        inst.undo(inst.applied.pop())


def _installed(name: str) -> object:
    return object_mapping(vars(meiva))[name]


def _call(owner: object, name: str) -> object:
    function = object_mapping(vars(owner))[name]
    assert callable(function)
    return function()


def _make_module(name: str) -> ModuleType:
    """Build a temporary module to serve as plugin namespace."""
    mod = ModuleType(f"_test_{name}")
    mod.greet = lambda: f"hello from {name}"  # type: ignore[attr-defined]
    mod.__doc__ = f"Plugin {name} description."
    return mod


# ── Basic attach behavior ──────────────────────────────────────────────


def test_install_namespace_attaches_to_meiva(installer: _Installer):
    """After the install, meiva.<name> is the passed-in module; agent calls resolve."""
    mod = _make_module("code")
    installer.namespace("code", mod)

    assert _installed("code") is mod
    assert _call(_installed("code"), "greet") == "hello from code"


def test_install_namespace_adds_to_all(installer: _Installer):
    """Added to __all_for_meiva__ — help(meiva) whitelist enumerates submodule."""
    installer.namespace("code", _make_module("code"))
    assert "code" in meiva.__all_for_meiva__


@pytest.mark.usefixtures("sdk_model_owner")
@pytest.mark.parametrize(
    "make_module",
    [
        pytest.param(lambda: _make_module("code"), id="ModuleType"),
        pytest.param(
            lambda: SimpleNamespace(greet=lambda: "hello from code", __doc__="ns plugin"),
            id="SimpleNamespace",
        ),
    ],
)
def test_install_namespace_visible_in_help(
    installer: _Installer, make_module: Callable[[], ModuleType | SimpleNamespace]
) -> None:
    """After installing a ModuleType or SimpleNamespace, `help(meiva)` output includes
    `from . import code` submodule reference — `_public_members` whitelist
    trust mode no longer hard-filters ismodule, SimpleNamespace is also expanded (review-fix #192:
    previously SimpleNamespace was silently skipped by help).
    """
    installer.namespace("code", make_module())

    buf = io.StringIO()
    with redirect_stdout(buf):
        meiva.help()
    output = buf.getvalue()

    assert "from . import code" in output, (
        f"help(meiva) missing code submodule reference, actual output:\n{output}"
    )


# ── Name validation (S1: two cases raised separately) ──────────────────


def test_install_namespace_invalid_identifier_raises(installer: _Installer):
    """Invalid identifier → InvalidNamespaceNameError (subclass of RegisterNamespaceError)."""
    with pytest.raises(meiva.InvalidNamespaceNameError, match="valid Python identifier"):
        installer.namespace("not-an-identifier", _make_module("x"))


def test_install_namespace_underscore_prefix_raises(installer: _Installer):
    """Starts with `_` → InvalidNamespaceNameError (framework/private convention)."""
    with pytest.raises(meiva.InvalidNamespaceNameError, match="cannot start with underscore"):
        installer.namespace("_private", _make_module("x"))


# ── Module type validation (C2: fail-fast added per review-fix) ────────


@pytest.mark.parametrize("bad_value", [123, None, "string", {"k": "v"}, [1, 2, 3]])
def test_install_namespace_invalid_module_raises(installer: _Installer, bad_value: object) -> None:
    """Non-ModuleType/SimpleNamespace → InvalidNamespaceModuleError raised immediately,
    prevents plugin authors passing wrong value leading to AttributeError months later when agent runs, losing root cause."""
    with pytest.raises(meiva.InvalidNamespaceModuleError, match="ModuleType or SimpleNamespace"):
        installer.namespace("code", bad_value)


def test_install_namespace_invalid_module_no_side_effect(installer: _Installer):
    """On module type validation failure, meiva should not be polluted — name doesn't enter __all_for_meiva__/sys.modules."""
    with pytest.raises(meiva.InvalidNamespaceModuleError):
        installer.namespace("code", 123)
    assert not hasattr(meiva, "code")
    assert "code" not in meiva.__all_for_meiva__
    assert "meiva.code" not in sys.modules


# ── Name collision (C4 layered exception + I1 case-sensitive test) ─────


def test_install_namespace_conflict_with_framework_raises(installer: _Installer):
    """Framework built-in meiva.files → FrameworkNamespaceConflictError."""
    with pytest.raises(meiva.FrameworkNamespaceConflictError, match=r"meiva\.files"):
        installer.namespace("files", _make_module("files"))


def test_install_namespace_conflict_with_getattr_served_attr_raises(installer: _Installer):
    """`GATEWAY_URL` is a top-level attr served by `__getattr__` (not in dir(meiva) but hasattr
    True); collision also is FrameworkNamespaceConflictError."""
    with pytest.raises(meiva.FrameworkNamespaceConflictError, match=r"meiva\.GATEWAY_URL"):
        installer.namespace("GATEWAY_URL", _make_module("x"))


# meiva:note
# MEIVA_SDK_DISABLE swaps sys.modules['meiva.<name>'] for a disabled-module sentinel at import
# time (before plugin load); the install must not clobber it — the namespace stays disabled
# (framework-owned, not overridable) and the sentinel keeps raising its legible error for
# downstream `meiva.code.anything` access.
def test_install_namespace_refuses_disabled_sentinel(installer: _Installer):
    from meiva.sdk_surface import sdk_disable

    sdk_disable.apply_entries(["code"])
    sentinel = sys.modules["meiva.code"]
    installer.applied.append(NamespaceAdded("code", sentinel, False))
    assert isinstance(sentinel, sdk_disable.DisabledSDKModule)
    with pytest.raises(meiva.FrameworkNamespaceConflictError, match="MEIVA_SDK_DISABLE"):
        installer.namespace("code", _make_module("code"))
    assert sys.modules["meiva.code"] is sentinel
    assert not hasattr(meiva, "code")
    assert "code" not in meiva.__all_for_meiva__


def test_install_namespace_case_sensitive_check(installer: _Installer):
    """`gateway_url` lowercase and `GATEWAY_URL` are not the same name (case-sensitive). Design
    intent: Python attributes are case-sensitive; plugin author writing lowercase `gateway_url`
    should not be ambiguously blocked by framework — it receives a real new namespace. This is by
    design, not a bug."""
    installer.namespace("gateway_url", _make_module("gateway_url"))
    assert _call(_installed("gateway_url"), "greet") == "hello from gateway_url"


def test_install_namespace_taken_by_another_plugin_raises_with_plugin_name(installer: _Installer):
    """A name an earlier plugin of the same install already holds → PluginNamespaceConflictError,
    whose message names the plugin that occupies it; nothing is attached."""
    with pytest.raises(
        meiva.PluginNamespaceConflictError, match="already installed by plugin 'first'"
    ):
        installer.namespace("code", _make_module("code2"), taken={"code": "first"})
    assert not hasattr(meiva, "code")


# ── Exception hierarchy (C4 + I4: mutually exclusive) ─────────────────


def test_exception_hierarchy_parents():
    """All install exceptions are under RegisterNamespaceError — plugin author can
    broadly catch with a single `except RegisterNamespaceError` to catch all."""
    assert issubclass(meiva.InvalidNamespaceNameError, meiva.RegisterNamespaceError)
    assert issubclass(meiva.InvalidNamespaceModuleError, meiva.RegisterNamespaceError)
    assert issubclass(meiva.NamespaceConflictError, meiva.RegisterNamespaceError)
    assert issubclass(meiva.FrameworkNamespaceConflictError, meiva.NamespaceConflictError)
    assert issubclass(meiva.PluginNamespaceConflictError, meiva.NamespaceConflictError)


def test_exception_hierarchy_not_overlapping():
    """InvalidName / InvalidModule / NamespaceConflict three groups mutually exclusive —
    plugin `except InvalidNamespaceNameError` won't accidentally swallow module type error."""
    assert not issubclass(meiva.NamespaceConflictError, meiva.InvalidNamespaceNameError)
    assert not issubclass(meiva.NamespaceConflictError, meiva.InvalidNamespaceModuleError)
    assert not issubclass(meiva.InvalidNamespaceModuleError, meiva.InvalidNamespaceNameError)
    # Also not swallowed by builtin ValueError (old design ValueError path removed)
    assert not issubclass(meiva.RegisterNamespaceError, ValueError)


# ── undo behavior + reinstall ────────────────────────────────────────


def test_namespace_undo_removes_attr_and_all(installer: _Installer):
    """The undo removes the attr + __all_for_meiva__ entry, meiva surface restored to pristine."""
    added_code = installer.namespace("code", _make_module("code"))
    added_ext = installer.namespace("ext", _make_module("ext"))

    installer.undo(added_ext)
    installer.undo(added_code)

    assert not hasattr(meiva, "code")
    assert not hasattr(meiva, "ext")
    assert "code" not in meiva.__all_for_meiva__
    assert "ext" not in meiva.__all_for_meiva__


def test_namespace_undo_does_not_touch_framework_namespaces(installer: _Installer):
    """The undo only removes what it installed, framework built-in submodules untouched."""
    framework_before = set(meiva.__all_for_meiva__)

    installer.undo(installer.namespace("code", _make_module("code")))

    assert set(meiva.__all_for_meiva__) == framework_before
    assert hasattr(meiva, "files")


def test_install_after_undo_reuses_name(installer: _Installer):
    """After the undo, a plugin can install the same name again — required for reload scenario."""
    installer.undo(installer.namespace("code", _make_module("code-v1")))

    installer.namespace("code", _make_module("code-v2"))
    assert _call(_installed("code"), "greet") == "hello from code-v2"


def test_install_namespace_visible_via_sys_modules(installer: _Installer):
    """sys.modules['meiva'].<name> is also the installed module — any import meiva in the same process
    sees the same module object (sys.modules singleton)."""
    mod = _make_module("code")
    installer.namespace("code", mod)

    meiva_from_sys = sys.modules["meiva"]
    assert object_of(getattr, meiva_from_sys, "code") is mod


# ── importable submodule (import meiva.<name>) ─────────────────────────────


def test_import_statement_resolves_installed_namespace(installer: _Installer):
    """`import meiva.code` succeeds once the namespace is installed — the LLM
    habit the import fix targets (agent bug: `import meiva.memory` raised
    ModuleNotFoundError while `meiva.memory.search` attribute access worked)."""
    installer.namespace("code", _make_module("code"))

    namespace: dict[str, object] = {}
    exec("import meiva.code", namespace)

    assert object_of(getattr, namespace["meiva"], "code") is _installed("code")
    assert _call(_installed("code"), "greet") == "hello from code"


def test_from_import_resolves_installed_namespace(installer: _Installer):
    """`from meiva import code` returns the installed namespace object."""
    installer.namespace("code", _make_module("code"))

    namespace: dict[str, object] = {}
    exec("from meiva import code", namespace)

    assert namespace["code"] is _installed("code")


def test_importlib_import_matches_package_attribute(installer: _Installer):
    """importlib.import_module exercises the same import machinery and serves
    the same object the package attribute holds."""
    mod = _make_module("code")
    installer.namespace("code", mod)

    assert import_module("meiva.code") is mod
    assert sys.modules["meiva.code"] is mod


def test_simple_namespace_install_is_importable_module(installer: _Installer):
    """A SimpleNamespace namespace is materialized as a real module: importable
    via `import meiva.<name>`, and the import returns the same object the
    package attribute serves."""
    installer.namespace("probe", SimpleNamespace(ping=lambda: "pong", __doc__="ns plugin"))

    assert isinstance(_installed("probe"), ModuleType)
    assert sys.modules["meiva.probe"] is _installed("probe")

    namespace: dict[str, object] = {}
    exec("import meiva.probe as probe", namespace)

    assert namespace["probe"] is _installed("probe")
    assert _call(_installed("probe"), "ping") == "pong"


@pytest.mark.usefixtures("sdk_model_owner")
def test_materialized_namespace_help_renders_members(installer: _Installer):
    """Materializing a SimpleNamespace must not change what help(meiva.<name>)
    renders — members stay discoverable through the synthesized
    __all_for_meiva__ surface (same names the namespace's vars() exposed)."""
    installer.namespace("code", SimpleNamespace(greet=lambda: "hello", __doc__="ns plugin"))

    buf = io.StringIO()
    with redirect_stdout(buf):
        meiva.help(_installed("code"))

    assert "def greet" in buf.getvalue()


def test_undo_removes_sys_modules_entry(installer: _Installer):
    """The undo drops the importable alias: afterwards `import meiva.code`
    fails again instead of serving a stale module."""
    installer.undo(installer.namespace("code", _make_module("code")))

    assert "meiva.code" not in sys.modules
    with pytest.raises(ModuleNotFoundError):
        import_module("meiva.code")


def test_install_undo_install_import_returns_fresh_module(installer: _Installer):
    """The reload round-trip stays consistent: after the second install the import
    serves the new object, never the stale one undone earlier."""
    added = installer.namespace("code", _make_module("code-v1"))
    first = sys.modules["meiva.code"]
    installer.undo(added)

    installer.namespace("code", _make_module("code-v2"))
    second = sys.modules["meiva.code"]

    assert first is not second
    assert import_module("meiva.code") is second
    assert _call(_installed("code"), "greet") == "hello from code-v2"
