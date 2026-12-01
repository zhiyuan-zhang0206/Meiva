import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent.extensions import catalog as catalog_mod
from agent.state import plugin_state_schema
from base import paths
from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from base.packages.plugins.enable_config import write_local
from base.packages.plugins.gate import ContributionMismatch
from base.packages.plugins.loading.registry import declarations
from base.packages.plugins.manifest import ManifestError
from base.paths import meiva_home
from meiva.sdk_surface.extensions import load_extensions

_PLUGIN_MODULE_PREFIXES = ("meiva_builtins.plugins.", "plugins.")


@pytest.fixture(autouse=True)
def _isolate_paths(unit_home: Path) -> None:
    del unit_home


@pytest.fixture(autouse=True)
def _restore_plugin_modules() -> Iterator[None]:
    before = {k: v for k, v in sys.modules.items() if k.startswith(_PLUGIN_MODULE_PREFIXES)}
    yield
    for key in [
        k for k in sys.modules if k.startswith(_PLUGIN_MODULE_PREFIXES) and k not in before
    ]:
        del sys.modules[key]
    sys.modules.update(before)


_DEMO_PLUGIN = '''
"""A demo plugin."""

__description__ = "declares one of nearly everything"

from base.packages.plugins.extensions import PluginContributions, PromptSection, SdkWrap


def _passthrough(inner, *args, **kwargs):
    return inner(*args, **kwargs)


def contribute() -> PluginContributions:
    return PluginContributions(sdk_wraps=(SdkWrap("files.read", _passthrough),))
'''

_DEMO_RUNTIME = """
from pydantic import BaseModel

from agent.hooks import Hook
from base.lm.catalog import ModelCatalog
from base.packages.plugins.extensions import PluginContributions, PromptSection
from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner


class DemoState(BaseModel):
    counter: int = 0


class _DemoHook(Hook):
    async def __call__(self, state, runtime, config, /):
        return None


def demo_section(_slices: object, *, catalog: ModelCatalog) -> str:
    return "## Demo"


def contribute() -> PluginContributions:
    return PluginContributions(
        system_prompt_sections=(PromptSection(demo_section),),
        before_turn=(_DemoHook(),),
        state=(DemoState,),
    )
"""


def _demo_manifest(name: str, *, runtime: bool) -> str:
    contributions: dict[str, list[str]] = {"sdkWraps": ["files.read"]}
    if runtime:
        contributions |= {"hooks": ["before_turn"], "systemPromptSections": ["demo_section"]}
    return json.dumps(
        {
            "apiVersion": 2,
            "name": name,
            "version": "1.0.0",
            "engines": {"meiva": ">=0.1.0"},
            "contributions": contributions,
        }
    )


def _write_plugin(
    home: Path, name: str, body: str, *, manifest: str | None = None, runtime: str | None = None
) -> Path:
    plugin_dir = paths.plugins_dir(home=home) / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.py").write_text(body)
    if runtime is not None:
        (plugin_dir / "agent_runtime.py").write_text(runtime)
    (plugin_dir / "meiva-plugin.json").write_text(
        manifest if manifest is not None else _demo_manifest(name, runtime=runtime is not None)
    )
    return plugin_dir


def _enable(**plugins: bool) -> None:
    write_local(
        {
            "plugins": {
                **{
                    p.name: {"enabled": False}
                    for p in paths.repo_plugins_dir().iterdir()
                    if p.is_dir() and not p.name.startswith(".") and (p / "plugin.py").exists()
                },
                **{name: {"enabled": on} for name, on in plugins.items()},
            }
        },
        home=meiva_home(),
    )


def test_every_surface_entry_point_renders_its_live_signature():
    for surface in catalog_mod.SURFACES:
        assert surface.entry_points, f"{surface.id} lists no entry point"
        for entry_point in surface.entry_points:
            rendered = catalog_mod.entry_point_signature(entry_point)
            assert rendered.startswith(f"{entry_point.__module__}.{entry_point.__qualname__}")
            assert "(" in rendered


def test_declarations_are_attributed_to_the_declaring_plugin(unit_home: Path):
    _write_plugin(unit_home, "demo", _DEMO_PLUGIN, runtime=_DEMO_RUNTIME)
    _enable(demo=True)

    catalog = catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home)
    view = catalog.plugin("demo")

    assert view.enabled is True
    assert view.description == "declares one of nearly everything"
    assert view.surface_counts() == {
        "hooks": 1,
        "state": 1,
        "sdkWraps": 1,
        "systemPromptSections": 1,
    }
    by_surface = {c.surface: c for c in view.contributions}
    assert by_surface["hooks"].identifier == "before_turn"
    assert by_surface["state"].identifier == "demo__counter"
    assert by_surface["sdkWraps"].identifier == "files.read"
    assert by_surface["systemPromptSections"].identifier == "demo_section"
    assert all(c.plugin == "demo" for c in view.contributions)


def test_a_disabled_plugin_reports_no_declarations(unit_home: Path):
    _write_plugin(unit_home, "demo", _DEMO_PLUGIN, runtime=_DEMO_RUNTIME)
    _enable(demo=False)

    view = catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home).plugin("demo")

    assert view.enabled is False
    assert view.contributions == ()


def test_a_reload_does_not_accumulate_contributions(unit_home: Path):
    _write_plugin(unit_home, "demo", _DEMO_PLUGIN, runtime=_DEMO_RUNTIME)
    _enable(demo=True)

    first = (
        catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home)
        .plugin("demo")
        .contributions
    )
    second = (
        catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home)
        .plugin("demo")
        .contributions
    )

    assert len(first) == len(second)


def test_framework_hooks_are_not_reported_as_plugin_contributions(unit_home: Path):
    from agent.graph.hooks.framework import framework_hooks

    _write_plugin(unit_home, "demo", _DEMO_PLUGIN, runtime=_DEMO_RUNTIME)
    _enable(demo=True)

    catalog = catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home)
    reported = {c.detail for view in catalog.plugins for c in view.contributions}
    framework = {
        f"{type(h).__module__}.{type(h).__qualname__}"
        for hooks in framework_hooks().values()
        for h in hooks
    }

    assert framework
    assert not reported & framework
    assert {c.plugin for view in catalog.plugins for c in view.contributions} == {"demo"}


_MANIFEST = """{
  "apiVersion": 2,
  "name": "declared",
  "version": "1.0.0",
  "engines": {"meiva": ">=0.1.0"},
  "contributions": {
    "hooks": ["before_turn"],
    "systemPromptSections": ["demo_section", "missing_section"],
    "skills": ["something-on-disk"]
  }
}"""

_DECLARED_PLUGIN = """
__description__ = "declares more than it provides"

from base.packages.plugins.extensions import PluginContributions, PromptSection, SdkWrap


def _passthrough(inner, *args, **kwargs):
    return inner(*args, **kwargs)


def contribute() -> PluginContributions:
    return PluginContributions(sdk_wraps=(SdkWrap("files.write", _passthrough),))
"""

_DECLARED_RUNTIME = """
from agent.hooks import Hook
from base.lm.catalog import ModelCatalog
from base.packages.plugins.extensions import PluginContributions, PromptSection


class _DeclaredHook(Hook):
    async def __call__(self, state, runtime, config, /):
        return None


def demo_section(_slices: object, *, catalog: ModelCatalog) -> str:
    return "## Declared"


def contribute() -> PluginContributions:
    return PluginContributions(
        system_prompt_sections=(PromptSection(demo_section),), before_turn=(_DeclaredHook(),)
    )
"""


def test_declared_vs_registered_reports_both_directions(unit_home: Path):
    _write_plugin(
        unit_home, "declared", _DECLARED_PLUGIN, manifest=_MANIFEST, runtime=_DECLARED_RUNTIME
    )
    _enable(declared=True)

    view = catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home).plugin(
        "declared"
    )
    assert view.manifest is not None
    statuses = {
        (e.surface, e.identifier): e.status for e in catalog_mod.declared_vs_registered(view)
    }

    assert statuses[("hooks", "before_turn")] == "ok"
    assert statuses[("systemPromptSections", "demo_section")] == "ok"
    assert statuses[("systemPromptSections", "missing_section")] == "declared-not-registered"
    assert statuses[("sdkWraps", "files.write")] == "registered-not-declared"


def test_a_plugin_without_a_manifest_fails_the_catalog(unit_home: Path):
    plugin_dir = _write_plugin(unit_home, "demo", _DEMO_PLUGIN, runtime=_DEMO_RUNTIME)
    (plugin_dir / "meiva-plugin.json").unlink()
    _enable(demo=True)

    with pytest.raises(ManifestError, match=r"demo.*meiva-plugin\.json not found"):
        catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home)


def test_install_time_manifest_keys_have_no_runtime_registry():
    assert {
        "skills",
        "commands",
        "mcpServers",
        "opsServices",
        "ui",
    } == catalog_mod.DECLARATION_ONLY_KEYS


def test_unknown_plugin_fails_fast_and_names_the_installed_ones(unit_home: Path):
    _write_plugin(unit_home, "demo", _DEMO_PLUGIN, runtime=_DEMO_RUNTIME)
    _enable(demo=True)
    catalog = catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home)

    with pytest.raises(catalog_mod.UnknownPluginError, match="demo"):
        catalog.plugin("nope")


def test_a_dashed_name_resolves_to_the_plugin_directory(unit_home: Path):
    _write_plugin(unit_home, "demo_plugin", _DEMO_PLUGIN)
    _enable(demo_plugin=True)

    assert (
        catalog_mod.build_catalog(sampling=fixed_sampling_owner(), home=unit_home)
        .plugin("demo-plugin")
        .name
        == "demo_plugin"
    )


_HOOK_POINTS = ("before_turn",)


def _gate_runtime(
    hooks: tuple[str, ...] = (), *, section: bool = True, state: str | None = None
) -> str:
    classes = "".join(
        f"class _{point.title().replace('_', '')}Hook(Hook):\n"
        "    async def __call__(self, state, runtime, config, /):\n"
        "        return None\n\n\n"
        for point in hooks
    )
    kwargs = [f"{point}=(_{point.title().replace('_', '')}Hook(),)" for point in hooks]
    if section:
        kwargs.append("system_prompt_sections=(PromptSection(gate_section),)")
    if state is not None:
        kwargs.append("state=(GateState,)")
    return (
        "from pydantic import BaseModel\n\n"
        "from agent.hooks import Hook\n"
        "from base.lm.catalog import ModelCatalog\n"
        "from base.packages.plugins.extensions import PluginContributions, PromptSection\n\n\n"
        f"{state or ''}\n\n"
        f"{classes}"
        "def gate_section(_slices: object, *, catalog: ModelCatalog) -> str:\n"
        '    return "## Gate"\n\n\n'
        "def contribute() -> PluginContributions:\n"
        f"    return PluginContributions({', '.join(kwargs)})\n"
    )


def _gate_manifest(
    name: str, *, hooks: tuple[str, ...] = (), sections: tuple[str, ...] = ()
) -> str:
    return json.dumps(
        {
            "apiVersion": 2,
            "name": name,
            "version": "1.0.0",
            "engines": {"meiva": ">=0.1.0"},
            "contributions": {"hooks": list(hooks), "systemPromptSections": list(sections)},
        }
    )


_GATE_PLUGIN = '__description__ = "a plugin under the load gate"\n'


# meiva:note
# The load's own reporter, as values: the plugins a load contained, with their errors.
class LoadFailures(list[tuple[str, BaseException]]):
    def __call__(self, name: str, exc: BaseException) -> None:
        self.append((name, exc))


@pytest.fixture
def load_failures() -> LoadFailures:
    return LoadFailures()


def _registered(load_failures: LoadFailures) -> dict[str, tuple[str, ...]]:
    registry = load_extensions(
        validate_state=plugin_state_schema,
        report=load_failures,
        sampling=fixed_sampling_owner(),
        home=meiva_home(),
    ).registry
    return {
        name: tuple(point for point in _HOOK_POINTS if contributions.hooks(point))
        for name, contributions in registry.plugins
    }


def test_a_plugin_whose_manifest_and_contribute_agree_is_admitted(
    load_failures: LoadFailures,
    unit_home: Path,
):
    _write_plugin(
        unit_home,
        "gate_ok",
        _GATE_PLUGIN,
        manifest=_gate_manifest("gate_ok", hooks=("before_turn",), sections=("gate_section",)),
        runtime=_gate_runtime(("before_turn",)),
    )
    _enable(gate_ok=True)

    assert _registered(load_failures) == {"gate_ok": ("before_turn",)}
    assert load_failures == []


@pytest.mark.parametrize(
    ("manifest_hooks", "provided_hooks", "problem"),
    [
        pytest.param(
            ("before_turn",),
            (),
            "hooks: 'before_turn' is declared but the plugin does not provide it",
            id="declared-hook-missing-from-contribute",
        ),
        pytest.param(
            (),
            ("before_turn",),
            "hooks: 'before_turn' is provided but not declared",
            id="provided-hook-not-declared",
        ),
    ],
)
def test_a_plugin_whose_manifest_and_contribute_disagree_on_hooks_is_excluded(
    load_failures: LoadFailures,
    manifest_hooks: tuple[str, ...],
    provided_hooks: tuple[str, ...],
    problem: str,
    unit_home: Path,
):
    _write_plugin(
        unit_home,
        "gate_bad",
        _GATE_PLUGIN,
        manifest=_gate_manifest("gate_bad", hooks=manifest_hooks, sections=("gate_section",)),
        runtime=_gate_runtime(provided_hooks),
    )
    _write_plugin(
        unit_home,
        "gate_ok",
        _GATE_PLUGIN,
        manifest=_gate_manifest("gate_ok", hooks=("before_turn",), sections=("gate_section",)),
        runtime=_gate_runtime(("before_turn",)),
    )
    _enable(gate_bad=True, gate_ok=True)

    assert _registered(load_failures) == {"gate_ok": ("before_turn",)}
    [(name, exc)] = load_failures
    assert name == "gate_bad"
    assert isinstance(exc, ContributionMismatch)
    assert problem in str(exc)
    assert "gate_bad" in {declaration.name for declaration in declarations(home=unit_home)}


@pytest.mark.parametrize(
    ("manifest_sections", "provides_section", "problem"),
    [
        pytest.param(
            ("gate_section",),
            False,
            "systemPromptSections: 'gate_section' is declared but the plugin does not provide it",
            id="declared-section-missing-from-contribute",
        ),
        pytest.param(
            (),
            True,
            "systemPromptSections: 'gate_section' is provided but not declared",
            id="provided-section-not-declared",
        ),
    ],
)
def test_a_plugin_whose_manifest_and_contribute_disagree_on_sections_is_excluded(
    load_failures: LoadFailures,
    manifest_sections: tuple[str, ...],
    provides_section: bool,
    problem: str,
    unit_home: Path,
):
    _write_plugin(
        unit_home,
        "gate_bad",
        _GATE_PLUGIN,
        manifest=_gate_manifest("gate_bad", hooks=("before_turn",), sections=manifest_sections),
        runtime=_gate_runtime(("before_turn",), section=provides_section),
    )
    _enable(gate_bad=True)

    assert _registered(load_failures) == {}
    [(name, exc)] = load_failures
    assert name == "gate_bad"
    assert isinstance(exc, ContributionMismatch)
    assert problem in str(exc)


def test_a_plugin_without_a_manifest_is_excluded(load_failures: LoadFailures, unit_home: Path):
    bare = _write_plugin(
        unit_home, "gate_bare", _GATE_PLUGIN, runtime=_gate_runtime(("before_turn",))
    )
    (bare / "meiva-plugin.json").unlink()
    _write_plugin(
        unit_home,
        "gate_ok",
        _GATE_PLUGIN,
        manifest=_gate_manifest("gate_ok", hooks=("before_turn",), sections=("gate_section",)),
        runtime=_gate_runtime(("before_turn",)),
    )
    _enable(gate_bare=True, gate_ok=True)

    assert _registered(load_failures) == {"gate_ok": ("before_turn",)}
    [(name, exc)] = load_failures
    assert name == "gate_bare"
    assert isinstance(exc, ManifestError)
    assert "meiva-plugin.json not found" in str(exc)


def test_an_invalid_state_declaration_excludes_the_plugin(
    load_failures: LoadFailures,
    unit_home: Path,
):
    core_state = "class GateState(BaseModel):\n    halted: bool = False\n"
    ok_manifest = _gate_manifest("gate_ok", hooks=("before_turn",), sections=("gate_section",))
    _write_plugin(
        unit_home,
        "gate_state",
        _GATE_PLUGIN,
        manifest=ok_manifest,
        runtime=_gate_runtime(("before_turn",), state=core_state),
    )
    _write_plugin(
        unit_home,
        "gate_ok",
        _GATE_PLUGIN,
        manifest=ok_manifest,
        runtime=_gate_runtime(("before_turn",)),
    )
    _enable(gate_state=True, gate_ok=True)

    assert _registered(load_failures) == {"gate_ok": ("before_turn",)}
    [(name, exc)] = load_failures
    assert name == "gate_state"
    assert isinstance(exc, ValueError)
    assert "halted" in str(exc)


def test_a_valid_state_declaration_is_admitted(load_failures: LoadFailures, unit_home: Path):
    state = "class GateState(BaseModel):\n    counter: int = 0\n"
    _write_plugin(
        unit_home,
        "gate_state",
        _GATE_PLUGIN,
        manifest=_gate_manifest("gate_state", sections=("gate_section",)),
        runtime=_gate_runtime(state=state),
    )
    _enable(gate_state=True)

    registry = load_extensions(
        validate_state=plugin_state_schema,
        report=load_failures,
        sampling=fixed_sampling_owner(),
        home=unit_home,
    ).registry

    assert [(plugin, cls.__name__) for plugin, cls in registry.state_classes()] == [
        ("gate_state", "GateState")
    ]
    assert load_failures == []
