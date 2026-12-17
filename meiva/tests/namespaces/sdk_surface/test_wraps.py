# meiva:note
# Wrap primitive behavior guards (`meiva/sdk_surface/wraps.py`).
#
# Wrap primitive: - install: `apply_wrap(target, wrapper, plugin, layers=)` replaces the meiva
# callable, records the layer in the ledger, and returns the `WrapAdded` record - introspection:
# `stack(target)` lists (plugin, wrapper) innermost-first; `wrappers()` maps every target -
# determinism: install order == plugin load order, last installed outermost - metadata: rendered
# signature drops `inner`, docstring is the wrapper's own or the inherited one, function-
# attached members carry through - control flow: short-circuit (skip inner) + retry (call inner
# twice) - plugin attribution: the layer is recorded under the plugin that declared it -
# activation telemetry: a plugin layer that does not call inner exactly once records one
# `plugin_activation`; a transparent layer does not - reversing the record (`Build.revert`, the
# installer's own reversal) restores the original callable and empties the registry, and leaves a
# target alone that something else replaced or removed since - target errors: malformed dotted
# path, non-callable target
#
# A fake `meiva.probe` namespace holds the wrap targets so the real SDK is never patched; the
# fixtures reverse every installed wrap then remove the namespace.


import inspect
import types
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from base.agents.context import MeivaContext
from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from meiva.sdk_surface import install, process_context, wraps
from meiva.sdk_surface.installation import WrapAdded


def _passthrough(inner: Callable[..., object], *a: object, **k: object) -> object:
    return inner(*a, **k)


def _returning(value: str) -> Callable[..., object]:
    def wrapper(_inner: Callable[..., object], *_a: object, **_k: object) -> object:
        return value

    return wrapper


def _labelled(label: str) -> Callable[..., object]:
    def wrapper(inner: Callable[..., object], *a: object, **k: object) -> object:
        return f"{label}({inner(*a, **k)})"

    return wrapper


@pytest.fixture
def probe() -> Iterator[tuple[Any, Any, Any]]:
    """A throwaway root module with a `probe` namespace holding `fn` (documented, with an
    attached member), so wraps target it instead of a real SDK function. Typed `Any` so the
    intentionally dynamic module/function attribute writes stay unchecked."""

    def fn(x: object, y: object = 1, *, z: object = 2) -> str:
        """probe fn doc."""
        return f"fn({x},{y},{z})"

    # meiva:note
    # Tests assert the rendered signature text, so the typed test functions carry no annotations
    # at runtime.
    fn.__annotations__ = {}

    fn_any: Any = fn
    fn_any.MARKER = "attached"  # function-attached member, like meiva.understand.UnderstandError

    ns: Any = types.ModuleType("meiva_probe_ns")
    ns.__all_for_meiva__ = ["fn"]
    ns.fn = fn
    root: Any = types.ModuleType("meiva_probe_root")
    root.probe = ns
    yield root, ns, fn


# meiva:note
# The fixture's build ledger and the installs it holds.
#
# `probe(...)` installs one layer into the installer's own build ledger (`install.Build`) and
# returns its record; `undo(record)` reverses it once through the installer's reversal
# (`Build.revert`), the code `uninstall` and a plugin rollback run; `stack` / `wrappers` read the
# ledger back with the same projection `wraps.stack` applies to an installation's map, so a test can
# assert the registry view without an installation in the process.
class Probe:
    def __init__(self, root: Any) -> None:
        self.root = root
        self.build = install.Build()
        self._applied: list[WrapAdded] = []

    def __call__(
        # `Any` deliberately (the alias the fixture replaced was `Callable[..., ...]`):
        # the tests pass quick untyped lambdas as wrappers, and a concrete slot type
        # makes pyright report their partially-unknown types at 20 call sites.
        self,
        wrapper: Any,
        plugin: str = "myplugin",
        target: str = "probe.fn",
    ) -> WrapAdded:
        added = wraps.apply_wrap(target, wrapper, plugin, layers=self.build.layers, root=self.root)
        self._applied.append(added)
        return added

    def undo(self, added: WrapAdded) -> None:
        self._applied.remove(added)
        self.build.revert(added)

    def stack(self, target: str) -> list[tuple[str, Callable[..., Any]]]:
        return [(layer.feature, layer.wrapper) for layer in self.build.layers.get(target, ())]

    def wrappers(self) -> dict[str, list[tuple[str, Callable[..., Any]]]]:
        return {target: self.stack(target) for target in self.build.layers}

    def tear_down(self) -> None:
        while self._applied:
            self.undo(self._applied[-1])


@pytest.fixture
def apply(probe: tuple[Any, Any, Any]) -> Iterator[Probe]:
    """`apply(wrapper, plugin="myplugin", target="probe.fn")` installs one layer and returns its
    record; whatever is still installed is reversed newest-first before the probe root goes away."""
    fixture = Probe(probe[0])
    yield fixture
    fixture.tear_down()


def test_wrap_installs_and_stack_lists(probe: tuple[Any, Any, Any], apply: Probe):
    """wrap replaces the target; stack reports one (plugin, wrapper) layer."""
    _root, ns, fn = probe

    def w(inner: Callable[..., object], *a: object, **k: object) -> object:
        return inner(*a, **k)

    added = apply(w, "myplugin")
    assert added.layer.feature == "myplugin"
    # meiva:note
    # what a reversal puts back
    assert added.original is fn
    assert ns.fn is not fn  # target replaced by the chained closure
    assert apply.stack("probe.fn") == [("myplugin", w)]
    assert ns.fn(9) == "fn(9,1,2)"  # still calls through


def test_wrappers_maps_all_targets(probe: tuple[Any, Any, Any], apply: Probe):
    apply(_passthrough)
    allmap = apply.wrappers()
    assert set(allmap) == {"probe.fn"}
    assert len(allmap["probe.fn"]) == 1


def test_layers_are_attributed_to_their_declaring_plugin(probe: tuple[Any, Any, Any], apply: Probe):
    """Each layer is recorded under the plugin that declared it."""

    def w(inner: Callable[..., object], *a: object, **k: object) -> object:
        return inner(*a, **k)

    apply(w, "myplugin")
    assert apply.stack("probe.fn") == [("myplugin", w)]


def test_signature_drops_inner(probe: tuple[Any, Any, Any], apply: Probe):
    """The rendered signature is the wrapper's params minus the leading inner,
    so help()/inspect show the agent-facing arity."""
    _root, ns, _fn = probe

    def w(inner: Callable[..., object], x: object, y: object = 1, *, z: object = 2) -> object:
        return inner(x, y, z=z)

    w.__annotations__ = {}
    apply(w)
    assert str(inspect.signature(ns.fn)) == "(x, y=1, *, z=2)"


def test_added_kwarg_shows_in_signature(probe: tuple[Any, Any, Any], apply: Probe):
    """A wrapper may add a keyword; it appears in the rendered signature
    (fleet's `label` pattern)."""
    _root, ns, _fn = probe

    def w(
        inner: Callable[..., object],
        x: object,
        y: object = 1,
        *,
        z: object = 2,
        extra: object = None,
    ) -> object:
        return inner(x, y, z=z)

    apply(w)
    assert "extra" in inspect.signature(ns.fn).parameters


def test_wrapper_docstring_becomes_contract(probe: tuple[Any, Any, Any], apply: Probe):
    """A wrapper that writes its own docstring supplies the new contract."""
    _root, ns, _fn = probe

    def w(inner: Callable[..., object], *a: object, **k: object) -> object:
        """enhanced doc."""
        return inner(*a, **k)

    apply(w)
    assert inspect.getdoc(ns.fn) == "enhanced doc."


def test_transparent_wrapper_inherits_docstring(probe: tuple[Any, Any, Any], apply: Probe):
    """A wrapper with no docstring inherits the wrapped function's."""
    _root, ns, _fn = probe

    def w(inner: Callable[..., object], *a: object, **k: object) -> object:
        return inner(*a, **k)

    apply(w)
    assert inspect.getdoc(ns.fn) == "probe fn doc."


def test_function_attached_member_carries_through(probe: tuple[Any, Any, Any], apply: Probe):
    """Function-attached members (e.g. meiva.understand.UnderstandError) survive
    the wrap so the agent's documented attribute access keeps working."""
    _root, ns, _fn = probe
    apply(_passthrough)
    assert ns.fn.MARKER == "attached"


def test_stack_last_registered_is_outermost(probe: tuple[Any, Any, Any], apply: Probe):
    """Two layers nest in registration order — last registered wraps outermost."""
    _root, ns, _fn = probe
    calls: list[str] = []

    def inner_layer(inner: Callable[..., object], *a: object, **k: object) -> object:
        calls.append("inner-pre")
        r = inner(*a, **k)
        calls.append("inner-post")
        return r

    def outer_layer(inner: Callable[..., object], *a: object, **k: object) -> object:
        calls.append("outer-pre")
        r = inner(*a, **k)
        calls.append("outer-post")
        return r

    apply(inner_layer, "plugin_a")
    apply(outer_layer, "plugin_b")
    assert [p for p, _ in apply.stack("probe.fn")] == ["plugin_a", "plugin_b"]
    ns.fn(0)
    assert calls == ["outer-pre", "inner-pre", "inner-post", "outer-post"]


def test_short_circuit_skips_inner(probe: tuple[Any, Any, Any], apply: Probe):
    """A wrapper that does not call inner short-circuits (block / replace)."""
    _root, ns, _fn = probe
    apply(_returning("blocked"))
    assert ns.fn(1) == "blocked"


def test_retry_calls_inner_twice(probe: tuple[Any, Any, Any], apply: Probe):
    """A wrapper may call inner multiple times (retry)."""
    _root, ns, _fn = probe

    def double(inner: Callable[..., object], *a: object, **k: object) -> object:
        return f"{inner(*a, **k)}|{inner(*a, **k)}"

    apply(double)
    assert ns.fn(1) == "fn(1,1,2)|fn(1,1,2)"


# ── activation telemetry (an earlier issue) ────────────────────────────────────────


@pytest.fixture
def activations(
    sdk_model_owner: object, loguru_records: list[dict[str, Any]]
) -> Iterator[Callable[[], list[tuple[str, str, str, str]]]]:
    """Read (plugin, surface, identifier, detail) per recorded activation from the log records
    the real recorder wrote: an unattributed firing is never recorded, so these tests read the
    emitted stream, not a call log."""

    def read() -> list[tuple[str, str, str, str]]:
        return [
            (
                r["extra"]["plugin"],
                r["extra"]["surface"],
                r["extra"]["identifier"],
                r["extra"]["detail"],
            )
            for r in loguru_records
            if r["extra"].get("event") == "plugin_activation"
        ]

    previous = process_context.bind_context(MeivaContext(exec_model="deepseek-flash"))
    try:
        yield read
    finally:
        if previous is None:
            process_context.unbind_context()
        else:
            process_context.bind_context(previous)


def test_short_circuit_records_an_activation(
    probe: tuple[Any, Any, Any],
    apply: Probe,
    activations: Callable[[], list[tuple[str, str, str, str]]],
):
    """A plugin layer that skipped inner changed control flow — that is the fact
    philosophy §6 measures, keyed by the ledger's own surface/identifier."""
    _root, ns, _fn = probe
    apply(_returning("blocked"))

    assert ns.fn(1) == "blocked"
    assert activations() == [("myplugin", "sdkWraps", "probe.fn", "inner_calls=0")]


def test_retry_records_an_activation(
    probe: tuple[Any, Any, Any],
    apply: Probe,
    activations: Callable[[], list[tuple[str, str, str, str]]],
):
    _root, ns, _fn = probe

    def double(inner: Callable[..., object], *a: object, **k: object) -> object:
        return f"{inner(*a, **k)}|{inner(*a, **k)}"

    apply(double)

    ns.fn(1)
    assert activations() == [("myplugin", "sdkWraps", "probe.fn", "inner_calls=2")]


def test_transparent_wrap_records_nothing(
    probe: tuple[Any, Any, Any],
    apply: Probe,
    activations: Callable[[], list[tuple[str, str, str, str]]],
):
    """A layer that calls inner exactly once always runs once installed, so
    counting it would measure the installation rather than the shim."""
    _root, ns, _fn = probe
    apply(_passthrough)

    ns.fn(1)
    assert activations() == []


def test_counting_proxy_keeps_inner_transparent(probe: tuple[Any, Any, Any], apply: Probe):
    """The activation counter hands the wrapper a proxy for `inner`; it must
    present as the callable it replaces, or a wrapper that introspects `inner`
    (signature, attached members) would break under telemetry."""
    _root, ns, _fn = probe
    seen: dict[str, Any] = {}

    def w(inner: Any, *a: Any, **k: Any) -> Any:
        seen["signature"] = str(inspect.signature(inner))
        seen["marker"] = inner.MARKER
        return inner(*a, **k)

    apply(w)

    assert ns.fn(1) == "fn(1,1,2)"
    assert seen == {"signature": "(x, y=1, *, z=2)", "marker": "attached"}


# meiva:note
# Side-channel contract: an activation that cannot be recorded must not change what the wrapped
# call returns. Here the SDK installation carries no configuration authority, so reading the
# agent's model for the event fails; the call still returns and the failure is only logged.
def test_activation_recording_never_perturbs_the_call(
    probe: tuple[Any, Any, Any], apply: Probe, loguru_records: list[dict[str, Any]]
):
    _root, ns, _fn = probe
    apply(_returning("blocked"))

    assert ns.fn(1) == "blocked"
    [warning] = [r for r in loguru_records if r["level"].name == "WARNING"]
    assert "not recorded: reading the model failed" in warning["message"]


def test_undo_restores_and_empties(probe: tuple[Any, Any, Any], apply: Probe):
    """The undo restores the original callable and empties the registry."""
    _root, ns, fn = probe
    added = apply(_returning("wrapped"))
    assert ns.fn(1) == "wrapped"

    apply.undo(added)
    assert ns.fn is fn  # restored to the captured original
    assert apply.stack("probe.fn") == []
    assert apply.wrappers() == {}


def test_undoing_newest_first_peels_one_layer_at_a_time(probe: tuple[Any, Any, Any], apply: Probe):
    """With two layers stacked, undoing the outer one leaves the inner one installed and live."""
    _root, ns, fn = probe
    added_a = apply(_labelled("a"), "plugin_a")
    added_b = apply(_labelled("b"), "plugin_b")
    assert ns.fn(0) == "b(a(fn(0,1,2)))"

    apply.undo(added_b)
    assert [p for p, _ in apply.stack("probe.fn")] == ["plugin_a"]
    assert ns.fn(0) == "a(fn(0,1,2))"
    apply.undo(added_a)
    assert ns.fn is fn


def test_wrap_captures_the_base_callable_below_a_metering_recorder(
    probe: tuple[Any, Any, Any], apply: Probe
) -> None:
    """an earlier Task: the SDK metering recorder (installed at SDK import, before
    plugins load) is not a wrap layer. A wrap captures and chains over the base
    callable below it — so the undo restores the base, and no stale recorder
    stays alive inside the wrap chain."""
    from meiva.sdk_surface import metering

    _root, ns, fn = probe
    sampling = fixed_sampling_owner()
    ns.fn = metering.make_recorder(fn, "probe.fn", sampling, None)

    added = apply(_passthrough)

    assert ns.fn("x") == "fn(x,1,2)"  # the chain still runs

    apply.undo(added)
    sampling.close()
    assert ns.fn is fn  # the base, not the recorder proxy


# meiva:note
# A reversal puts the original callable back only while the parent still holds the wrap's own
# function. A target that something else replaced since keeps its replacement, and the layer still
# leaves the ledger.
def test_undo_leaves_a_target_replaced_since_alone(probe: tuple[Any, Any, Any], apply: Probe):
    _root, ns, _fn = probe
    added = apply(_passthrough)

    def replacement(x: Any) -> str:
        return f"replaced({x})"

    ns.fn = replacement
    apply.undo(added)

    assert ns.fn is replacement
    assert apply.stack("probe.fn") == []
    assert apply.wrappers() == {}


def test_undo_does_not_recreate_a_target_removed_since(probe: tuple[Any, Any, Any], apply: Probe):
    _root, ns, _fn = probe
    added = apply(_passthrough)

    del ns.fn
    apply.undo(added)

    assert not hasattr(ns, "fn")
    assert apply.wrappers() == {}


# meiva:note
# The parent holds the newer layer's function, not the older one's, so the older record's reversal
# does not touch the target; the newer layer stays registered and live.
def test_undoing_the_older_layer_first_leaves_the_newer_one_installed(
    probe: tuple[Any, Any, Any], apply: Probe
):
    _root, ns, _fn = probe
    added_a = apply(_labelled("a"), "plugin_a")
    added_b = apply(_labelled("b"), "plugin_b")

    apply.undo(added_a)

    assert ns.fn is added_b.chained
    assert [p for p, _ in apply.stack("probe.fn")] == ["plugin_b"]
    assert ns.fn(0) == "b(a(fn(0,1,2)))"


def _bare(inner: Callable[[], Any]) -> Any:
    return inner()


def test_wrap_invalid_target_raises(probe: tuple[Any, Any, Any]):
    root, _ns, _fn = probe
    with pytest.raises(wraps.WrapTargetError, match="dotted path"):
        wraps.apply_wrap("probe..fn", _bare, "myplugin", layers={}, root=root)
    with pytest.raises(wraps.WrapTargetError, match="dotted path"):
        wraps.apply_wrap("_private.fn", _bare, "myplugin", layers={}, root=root)


def test_wrap_noncallable_target_raises(probe: tuple[Any, Any, Any]):
    root, ns, _fn = probe
    ns.value = 3
    with pytest.raises(wraps.WrapTargetError, match="not callable"):
        wraps.apply_wrap("probe.value", _bare, "myplugin", layers={}, root=root)


def test_wrap_missing_target_is_a_typed_refusal(probe: tuple[Any, Any, Any]) -> None:
    root, _ns, _fn = probe
    with pytest.raises(wraps.WrapTargetError, match="does not resolve"):
        wraps.apply_wrap("probe.missing", _bare, "myplugin", layers={}, root=root)


def test_wrap_descriptor_attribute_error_is_not_a_refusal(probe: tuple[Any, Any, Any]) -> None:
    error = AttributeError("descriptor implementation failed")

    class BrokenTarget:
        @property
        def broken(self) -> Any:
            raise error

    root, namespace, _fn = probe
    namespace.target = BrokenTarget()
    with pytest.raises(AttributeError) as caught:
        wraps.apply_wrap("probe.target.broken", _bare, "myplugin", layers={}, root=root)
    assert caught.value is error
