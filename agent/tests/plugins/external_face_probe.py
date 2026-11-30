# meiva:link base/packages/plugins/docs/runtime-contributions.md

from __future__ import annotations

import dis
import importlib.abc
import sys
from collections.abc import Callable
from pathlib import Path
from types import CodeType, FrameType

from base.packages.plugins.extensions import ExtensionRegistry

type Trace = Callable[[FrameType, str, object], Trace | None]

_EXPLICIT_FROMLIST = {
    "explicit_fromlist_cold",
    "explicit_fromlist_warm",
    "positional_fromlist_warm",
}
_COLLISIONS = {"collision", "collision_refresh", "collision_disable"}
_ACCEPTED = {"cold", "cold_harness", "warm", "disabled_stale"}

_NATIVE = (
    "agent.graph",
    "agent.runtime.native",
    "agent.checkpoint",
    "agent.state",
    "agent.hooks",
    "base.agents.context.external_attachment.plugin_state_codec",
    "base.agents.context.external_attachment.state_schema",
    "langgraph",
)


def forbidden(name: str) -> bool:
    native_face = name.startswith(("plugins.", "meiva_builtins.plugins.")) and name.endswith(
        ".agent_runtime"
    )
    return native_face or any(name == prefix or name.startswith(prefix + ".") for prefix in _NATIVE)


class ImportGuard(importlib.abc.MetaPathFinder):
    def __init__(self, root: Path) -> None:
        self.root = root
        self.attempts: list[str] = []
        self.imports: dict[CodeType, dict[int, str]] = {}

    def reject(self, name: str) -> None:
        if forbidden(name):
            self.attempts.append(name)

    def find_spec(self, fullname: str, *_args: object) -> None:
        self.reject(fullname)

    def profile(self, frame: FrameType, event: str, _arg: object) -> None:
        if event == "call" and frame.f_code.co_name in {"_gcd_import", "_find_and_load"}:
            name = frame.f_locals.get("name")
            if isinstance(name, str) and forbidden(name):
                self.attempts.append(name)

    def trace(self, frame: FrameType, event: str, _arg: object) -> Trace | None:
        if event == "call":
            code = frame.f_code
            if code not in self.imports:
                self.imports[code] = (
                    {
                        instruction.offset: instruction.argrepr
                        for instruction in dis.get_instructions(code)
                        if instruction.opname in {"IMPORT_NAME", "IMPORT_FROM"}
                    }
                    if any(forbidden(name) or name in {"agent", "graph"} for name in code.co_names)
                    else {}
                )
            if not self.imports[code]:
                return None
            frame.f_trace_opcodes = True
            return self.trace
        if event == "opcode":
            name = self.imports[frame.f_code].get(frame.f_lasti, "")
            if forbidden(name) or name == "graph":
                self.attempts.append(name)
        return self.trace

    def audit(self, event: str, args: tuple[object, ...]) -> None:
        if event != "exec" or not args or not isinstance(code := args[0], CodeType):
            return
        path = Path(code.co_filename)
        if path.is_relative_to(self.root):
            path = path.relative_to(self.root)
        self.reject(".".join(path.with_suffix("").parts))
        if path.name == "agent_runtime.py" and "plugins" in path.parts:
            self.reject("plugins.hidden.agent_runtime")


def _warm(home: Path) -> Callable[[], int]:
    from agent.state import plugin_state_schema
    from base.packages.plugins.loading import FaceMode
    from base.packages.plugins.loading.faces import import_faces

    native = import_faces(home=home, mode=FaceMode.NATIVE, validate_state=plugin_state_schema)
    assert "agent.graph" in sys.modules
    assert {name for name, _ in native.registry.hooks("before_turn")} == {
        "meiva_memory",
        "meiva_self_evolution",
        "meiva_to_user",
    }
    assert tuple(native.registry.preparation_hooks()) == ()
    return lambda: len(tuple(native.registry.hooks("before_turn")))


def verify_preparation(registry: ExtensionRegistry, home: Path) -> None:
    from agent.preparation.prepare import prepare_hook
    from base.api_contracts.preparation import HookPayload, HookState
    from base.lm.harness.handoff import RefreshContext

    assert tuple(registry.hooks("before_turn")) == ()
    assert tuple(registry.state_classes()) == ()
    hooks = tuple(registry.preparation_hooks())
    assert tuple(name for name, _ in hooks) == (
        "meiva_memory",
        "meiva_self_evolution",
        "meiva_to_user",
        "probe",
    )
    handoffs = dict(registry.harness_contributions())
    assert set(handoffs) == {"meiva_memory", "meiva_fleet"}
    (refresh,) = handoffs["meiva_memory"].refreshes
    assert [item.key for item in refresh(RefreshContext(home, home / "workspaces/20", 20))] == [
        "meiva_memory.personal",
    ]
    observations: dict[str, HookPayload] = {
        "meiva_memory": {"enabled": True},
        "meiva_to_user": {"words": 20, "limit": 10, "cadence": "once_per_compaction"},
    }
    payloads: dict[str, HookPayload] = {"meiva_to_user": {"panel_written": True}}
    executed = [
        prepare_hook(
            hook,
            HookState(name, hook.name, 1, 0, payloads.get(name, {})),
            attempt_id="attempt",
            compact_version=2,
            observation=observations.get(name, {}),
        ).update
        for name, hook in hooks
    ]
    assert executed[0].payload == {"window": 2, "injected_paths": []}
    assert executed[1].effects == ("ensure_to_do_better",)
    assert executed[2].note is not None and "20 words" in executed[2].note
    assert executed[3].note == "external plugin ran"


def verify_sdk_rollback(*, refresh: bool) -> None:
    import meiva
    from base.packages.plugins.loading import FaceMode
    from meiva.sdk_surface.installation import installed

    snapshot = installed()
    if not refresh:
        assert snapshot is None
        assert not hasattr(meiva, "collision_probe")
        return
    assert snapshot is not None and snapshot.face_mode is FaceMode.SURFACE
    assert "aaa_probe" in dict(snapshot.registry.plugins)
    assert "adversarial_probe" not in dict(snapshot.registry.plugins)


def verify_refusal(home: Path, scenario: str) -> None:
    from agent.preparation.prepare import prepare_hook
    from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
    from base.api_contracts.preparation import HookState
    from base.packages.plugins.loading import ExternalPreparationUnavailableError, FaceMode
    from base.packages.plugins.loading.faces import import_faces
    from meiva.sdk_surface.extensions import load_extensions

    if scenario == "collision_disable":
        verify_disable_rollback(home)
        return
    if scenario in _EXPLICIT_FROMLIST:
        verify_explicit_fromlist_refusal(home)
        return
    if scenario == "collision_refresh":
        _ = load_extensions(home=home, mode=FaceMode.SURFACE, sampling=fixed_sampling_owner())
    try:
        if scenario in {"collision", "collision_refresh"}:
            _ = load_extensions(home=home, mode=FaceMode.EXTERNAL, sampling=fixed_sampling_owner())
        else:
            loaded = import_faces(home=home, mode=FaceMode.EXTERNAL)
            if scenario in {"lazy", "lazy_indirect", "cached_fromlist"}:
                hook = dict(loaded.registry.preparation_hooks())["adversarial_probe"]
                _ = prepare_hook(
                    hook,
                    HookState("adversarial_probe", hook.name, 1, 0, {}),
                    attempt_id="attempt",
                    compact_version=0,
                    observation={},
                )
    except ExternalPreparationUnavailableError as exc:
        assert "adversarial_probe" in str(exc), str(exc)
        if scenario not in {
            "legacy",
            "collision",
            "collision_refresh",
            "native_registration",
            "enabled_stale",
        }:
            assert "attempted to import" in str(exc), str(exc)
        if scenario in _COLLISIONS:
            verify_sdk_rollback(refresh=scenario == "collision_refresh")
    else:
        raise AssertionError(f"External accepted incompatible plugin in {scenario}")


def verify_explicit_fromlist_refusal(home: Path) -> None:
    from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
    from base.packages.plugins.loading import ExternalPreparationUnavailableError, FaceMode
    from meiva.sdk_surface.extensions import load_extensions

    graph_before = "agent.graph" in sys.modules
    loaded = load_extensions(home=home, mode=FaceMode.EXTERNAL, sampling=fixed_sampling_owner())
    hook = dict(loaded.registry.preparation_hooks())["adversarial_probe"]
    try:
        _ = hook.prepare({}, 0, {})
    except ExternalPreparationUnavailableError as exc:
        assert "adversarial_probe" in str(exc) and "import agent.graph" in str(exc), str(exc)
    else:
        raise AssertionError("External accepted an explicit Native from-list import")
    assert ("agent.graph" in sys.modules) is graph_before


def verify_sdk_exports() -> tuple[tuple[str, ...], object, object]:
    import meiva
    from base.host.boundary.untyped import object_of

    exports = tuple(meiva.__all_for_meiva__)
    files = sys.modules["meiva.files"]
    shell = sys.modules["meiva.shell"]
    sessions = sys.modules["meiva.shell.sessions"]
    sdk_self = sys.modules["meiva.self"]
    assert "files" in exports and object_of(getattr, meiva, "files") is files
    assert callable(object_of(getattr, files, "read"))
    assert sessions is object_of(getattr, shell, "sessions")
    assert callable(object_of(getattr, sdk_self, "terminate"))
    assert "meiva.unregistered_probe" not in sys.modules
    assert object_of(getattr, meiva, "collision_probe") is sys.modules["meiva.collision_probe"]
    return exports, files, sessions


def verify_disable_rollback(home: Path) -> None:
    from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
    from base.packages.plugins.loading import ExternalPreparationUnavailableError, FaceMode
    from meiva.sdk_surface.extensions import load_extensions
    from meiva.sdk_surface.installation import installed

    _ = load_extensions(home=home, mode=FaceMode.SURFACE, sampling=fixed_sampling_owner())
    prior = installed()
    assert prior is not None
    prior_exports = verify_sdk_exports()
    assert {"meiva_code", "meiva_to_user"} <= dict(prior.registry.plugins).keys()
    try:
        _ = load_extensions(
            home=home,
            mode=FaceMode.EXTERNAL,
            disabled_entries=("files", "unregistered_probe", "shell.sessions", "self.set_label"),
        )
    except ExternalPreparationUnavailableError as exc:
        assert "adversarial_probe" in str(exc), str(exc)
    else:
        raise AssertionError("External accepted conflicting SDK namespaces")
    restored = installed()
    assert restored is not None and restored.face_mode is FaceMode.SURFACE
    assert restored.registry == prior.registry
    assert restored.wrap_layers == prior.wrap_layers
    assert restored.disabled == prior.disabled == frozenset[str]()
    assert verify_sdk_exports() == prior_exports


def exercise(home: Path, scenario: str, guard: ImportGuard) -> None:
    from base.agents.context import MeivaContext
    from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
    from base.lm.catalog import CatalogBuilder
    from base.packages.plugins.loading import FaceMode
    from base.packages.plugins.loading.faces import import_faces, load_agent_faces
    from meiva.sdk_surface.extensions import load_extensions
    from meiva.sdk_surface.process_context import bound_context

    if scenario not in _ACCEPTED:
        verify_refusal(home, scenario)
        return

    _ = import_faces(home=home, mode=FaceMode.SURFACE)
    assert "plugins.probe.external_preparation" not in sys.modules
    load_agent_faces(home=home, mode=FaceMode.EXTERNAL)
    assert "plugins.probe.external_preparation" in sys.modules
    external = import_faces(home=home, mode=FaceMode.EXTERNAL)
    if scenario in {"cold", "cold_harness", "disabled_stale"}:
        assert not [name for name in sys.modules if forbidden(name)]
    sdk_external = load_extensions(
        home=home,
        mode=FaceMode.EXTERNAL,
        sampling=fixed_sampling_owner(),
        catalog=CatalogBuilder({}).build(),
    )
    import meiva

    if scenario == "cold_harness":
        assert bound_context() is None
        forbidden_modules = [name for name in sys.modules if forbidden(name)]
        assert not forbidden_modules, forbidden_modules
        verify_preparation(sdk_external.registry, home)
        assert not guard.attempts, guard.attempts
        return

    meiva.ensure_plugins_loaded(surface=False, context=MeivaContext(meiva_home=home, environ={}))
    refreshed = load_extensions(home=home)
    for loaded in (external, sdk_external, refreshed):
        verify_preparation(loaded.registry, home)
    assert guard.attempts == []


def probe(home: Path, scenario: str) -> None:
    native = (
        _warm(home)
        if scenario
        in {
            "warm",
            "cached",
            "cached_fromlist",
            "explicit_fromlist_warm",
            "positional_fromlist_warm",
        }
        else None
    )
    guard = ImportGuard(Path(__file__).resolve().parents[3])
    sys.meta_path.insert(0, guard)
    sys.addaudithook(guard.audit)
    sys.setprofile(guard.profile)
    sys.settrace(guard.trace)
    try:
        exercise(home, scenario, guard)
    finally:
        sys.settrace(None)
        sys.setprofile(None)
    if native is not None:
        assert native() == 3


if __name__ == "__main__":
    probe(Path(sys.argv[1]), sys.argv[2])
