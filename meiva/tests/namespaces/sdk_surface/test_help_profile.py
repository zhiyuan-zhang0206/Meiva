# meiva:note
# Per-model SDK help: the profile a model reads, and the doc variants a target declares.
from __future__ import annotations

import ast
import contextlib
import io
import types
from pathlib import Path
from typing import Any

import pytest

from base.lm.registry import ModelSpec
from meiva.sdk_surface.help import ModelHelpProfile, doc_variants, render

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


def _render_text(target: Any, *, profile: ModelHelpProfile) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        render(target, profile=profile)
    return buf.getvalue()


def _greet(name: str) -> str:
    return name


_greet.__doc__ = "Greet someone by name."


def _fake_namespace() -> Any:
    mod: Any = types.ModuleType("fakemod")
    mod.__doc__ = "Fake namespace."
    mod.__all_for_meiva__ = ["greet"]
    mod.greet = doc_variants(terse="Say hi.", detailed="Greet the person by name.")(_greet)
    return mod


class _Thing:
    pass


_Thing.__doc__ = "A documented thing with a longer contract."


def test_doc_variants_replace_the_function_text_for_the_named_style() -> None:
    mod = _fake_namespace()

    plain = _render_text(mod, profile=ModelHelpProfile())
    terse = _render_text(mod, profile=ModelHelpProfile(doc_style="terse"))

    assert '"""Greet someone by name."""' in plain
    assert '"""Say hi."""' in terse
    assert "Greet someone by name." not in terse


def test_a_style_the_target_does_not_declare_keeps_the_docstring() -> None:
    mod = _fake_namespace()

    rendered = _render_text(mod, profile=ModelHelpProfile(doc_style="blunt"))

    assert '"""Greet someone by name."""' in rendered


def test_a_variant_can_restate_the_namespace_docstring() -> None:
    mod = _fake_namespace()
    doc_variants(terse="Short namespace.")(mod)

    rendered = _render_text(mod, profile=ModelHelpProfile(doc_style="terse"))

    assert '"""Short namespace."""' in rendered
    assert "Fake namespace." not in rendered


def test_a_variant_can_replace_a_class_docstring() -> None:
    mod: Any = types.ModuleType("fakemod")
    mod.__doc__ = "Fake namespace."
    mod.__all_for_meiva__ = ["Thing"]
    mod.Thing = doc_variants(terse="A thing.")(_Thing)

    rendered = _render_text(mod, profile=ModelHelpProfile(doc_style="terse"))

    assert "A thing." in rendered
    assert "longer contract" not in rendered


def test_the_profile_hides_the_members_it_names() -> None:
    mod = _fake_namespace()

    rendered = _render_text(
        mod, profile=ModelHelpProfile(hidden_members=frozenset({"fakemod.greet"}))
    )

    assert "greet" not in rendered


def test_the_profile_merges_the_capability_gate_with_the_declaration(
    model_catalog: Any, add_models: Any
) -> None:
    catalog = add_models(
        model_catalog,
        {
            "text-only": ModelSpec(provider="probe"),
            "declared": ModelSpec(
                provider="probe",
                media_types=frozenset({"image"}),
                sdk_hidden_members=frozenset({"meiva.shell.sessions.deep"}),
                sdk_doc_style="terse",
            ),
        },
    )

    text_only = ModelHelpProfile.for_model("text-only", catalog=catalog)
    declared = ModelHelpProfile.for_model("declared", catalog=catalog)

    assert text_only.hidden_members == frozenset({"meiva.self.attach"})
    assert text_only.doc_style is None
    assert declared.hidden_members == frozenset({"meiva.shell.sessions.deep"})
    assert declared.doc_style == "terse"


def test_a_process_that_names_no_model_gets_the_empty_profile() -> None:
    from base.api_contracts.agent_contract import Harness

    profile = ModelHelpProfile.for_process(
        harness=Harness.MEIVA, external_attach=False, model_setting=None, catalog=None
    )
    assert profile == ModelHelpProfile()


def test_external_harness_profile_hides_attach_and_compact_in_self(
    model_catalog: Any,
) -> None:
    import meiva
    from base.api_contracts.agent_contract import Harness
    from meiva.sdk_surface.pure.render.hidden import HARNESS_HIDDEN_SELF_MEMBERS

    first_model = sorted(model_catalog.models)[0]
    profile = ModelHelpProfile.for_model(
        first_model, catalog=model_catalog, harness=Harness.CLAUDE_CODE
    )
    assert profile.hidden_members >= HARNESS_HIDDEN_SELF_MEMBERS

    self_help = _render_text(meiva.self, profile=profile)
    assert "def terminate(" not in self_help
    assert "AGENT_ID" in self_help
    assert "MACHINE_SPEC" in self_help
    assert "def compact(" not in self_help
    assert "def attach(" not in self_help

    overview_help = _render_text(meiva, profile=profile)
    assert "Your own runtime: AGENT_ID, MACHINE_SPEC." in overview_help


@pytest.mark.parametrize("mode", ["prefix", "naive"])
def test_non_sdk_delivery_mode_hides_ui_publish(model_catalog: Any, mode: str) -> None:
    import meiva
    from base.api_contracts.agent_contract import Harness

    first_model = sorted(model_catalog.models)[0]
    model_profile = ModelHelpProfile.for_model(
        first_model, catalog=model_catalog, user_delivery_mode=mode
    )
    assert "meiva.ui.publish" in model_profile.hidden_members

    process_profile = ModelHelpProfile.for_process(
        harness=Harness.MEIVA,
        external_attach=False,
        model_setting=None,
        catalog=None,
        user_delivery_mode=mode,
    )
    assert "meiva.ui.publish" in process_profile.hidden_members

    ui_help = _render_text(meiva.ui, profile=model_profile)
    assert "def publish(" not in ui_help
    assert "def ask(" in ui_help
    assert "def close_question(" in ui_help

    overview_help = _render_text(meiva, profile=model_profile)
    assert "User questioning namespace — ask questions." in overview_help


def test_sdk_delivery_mode_exposes_ui_publish(model_catalog: Any) -> None:
    import meiva
    from base.api_contracts.agent_contract import Harness

    first_model = sorted(model_catalog.models)[0]
    model_profile = ModelHelpProfile.for_model(
        first_model, catalog=model_catalog, user_delivery_mode="sdk"
    )
    assert "meiva.ui.publish" not in model_profile.hidden_members

    process_profile = ModelHelpProfile.for_process(
        harness=Harness.MEIVA,
        external_attach=False,
        model_setting=None,
        catalog=None,
        user_delivery_mode="sdk",
    )
    assert "meiva.ui.publish" not in process_profile.hidden_members

    ui_help = _render_text(meiva.ui, profile=model_profile)
    assert "def publish(" in ui_help
    assert "def ask(" in ui_help


@pytest.mark.parametrize(("mode", "visible"), [("prefix", False), ("naive", False), ("sdk", True)])
def test_live_meiva_help_hides_ui_publish_by_context_delivery_mode(
    mode: str, visible: bool
) -> None:
    import meiva
    from base.agents.context import MeivaContext
    from base.config.tests.configuration import defaults
    from base.host.env.agent_slices import AgentSlices
    from meiva.sdk_surface import process_context

    slices = AgentSlices.resolve({"user_delivery_mode": mode}, default_reader=defaults())
    previous = process_context.bind_context(MeivaContext(agent=slices))
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            meiva.help(meiva.ui)
        rendered = buf.getvalue()
    finally:
        if previous is None:
            process_context.unbind_context()
        else:
            process_context.bind_context(previous)

    assert ("def publish(" in rendered) is visible
    assert "def ask(" in rendered


def _declared_styles(repo_root: Path) -> set[str]:
    styles: set[str] = set()
    for root in (repo_root / "meiva", repo_root / "meiva_builtins/plugins"):
        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "doc_variants":
                    styles.update(keyword.arg for keyword in node.keywords if keyword.arg)
    return styles


def test_every_style_a_model_names_is_declared_by_some_target(model_catalog: Any) -> None:
    repo_root = Path(__file__).resolve().parents[4]
    wanted = {spec.sdk_doc_style for spec in model_catalog.models.values() if spec.sdk_doc_style}
    if not wanted:
        pytest.skip("no model declares a help doc style yet")

    assert wanted <= _declared_styles(repo_root)
