# meiva:note
# Per-model SDK help: the profile a model reads, and the doc variants a target declares.
from __future__ import annotations

import contextlib
import io

import pytest

from base.api_contracts.runtime.agent.agent_contract import Harness
from meiva.sdk_surface.introspection.help import ModelHelpProfile, render
from meiva.sdk_surface.introspection.render.hidden import hidden_self_members
from meiva_harness.lm.catalog import ModelCatalog

EXTERNAL_HIDDEN = frozenset({"meiva.self.attach", "meiva.self.compact"})

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


def _render_text(target: object, *, profile: ModelHelpProfile) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        render(target, profile=profile)
    return buf.getvalue()


def _greet(name: str) -> str:
    return name


_greet.__doc__ = "Greet someone by name."


class _Thing:
    pass


_Thing.__doc__ = "A documented thing with a longer contract."


def test_external_harness_profile_hides_attach_and_compact_in_self(
    model_catalog: ModelCatalog,
) -> None:
    import meiva

    first_model = sorted(model_catalog.models)[0]
    profile = ModelHelpProfile.for_model(
        first_model, catalog=model_catalog, harness=Harness.CLAUDE_CODE
    )
    expected_hidden = hidden_self_members(Harness.CLAUDE_CODE)
    assert expected_hidden == EXTERNAL_HIDDEN
    assert profile.hidden_members >= expected_hidden

    self_help = _render_text(meiva.self, profile=profile)
    assert "def terminate(" not in self_help
    assert "AGENT_ID" in self_help
    assert "MACHINE_SPEC" in self_help
    assert "def restart(" in self_help
    assert "def compact(" not in self_help
    assert "def attach(" not in self_help
    overview_help = _render_text(meiva, profile=profile)
    assert "from . import self" in overview_help
