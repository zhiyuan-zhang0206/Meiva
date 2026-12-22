# meiva:note
# `meiva/self/lifecycle_plans.py` unit tests: whether the harness a process runs under may take a
# lifecycle action (on the context and the stored row), the overlay a restart stores with the receipt of a withdrawn model, and
# the texts of a compaction. Asserted by value; compaction against a real database is covered by
# `meiva/tests/failures/test_self_compact_publish.py`.
# meiva:link meiva/self/README.md

from __future__ import annotations

import pytest

import meiva
from meiva.sdk_surface.pure.caller.identity_plan import meiva_harness_refusal
from meiva.self.lifecycle_plans import (
    compact_notice,
)
from meiva_harness.lm.tests.packages.model_catalog import add_models as add_models
from meiva_harness.lm.tests.packages.model_catalog import model_catalog as model_catalog


@pytest.mark.parametrize("action", ["attach", "compact"])
def test_the_meiva_harness_may_take_every_action(action: str) -> None:
    assert meiva_harness_refusal("meiva", action) is None


@pytest.mark.parametrize("action", ["attach", "compact"])
def test_an_external_harness_context_is_refused_the_actions_the_meiva_harness_loop_owns(
    action: str,
) -> None:
    refused = meiva_harness_refusal("claude_code", action)
    assert refused is not None
    assert f"meiva.self.{action}()" in refused
    assert "'claude_code'" in refused


@pytest.mark.parametrize("action", ["attach", "compact"])
def test_an_external_harness_that_is_not_named_is_refused_too(action: str) -> None:
    refused = meiva_harness_refusal(None, action)
    assert refused is not None
    assert "only supported on the Meiva Harness" in refused


def test_the_attach_refusal_points_an_external_harness_to_its_own_read_tools() -> None:
    refused = meiva_harness_refusal("codex", "attach")
    assert refused is not None
    assert "read tools" in refused


def test_the_compact_refusal_points_an_external_harness_to_slash_compact() -> None:
    refused = meiva_harness_refusal("codex", "compact")
    assert refused is not None
    assert "caller-authored summary" in refused
    assert "/compact" in refused
    assert "compact()" in refused


def test_a_compaction_reports_only_the_length_of_its_summary() -> None:
    notice = compact_notice("abc" * 10)
    assert notice.audit_payload == {"compact_kind": "summary", "length": 30}
    assert notice.request_content == "[compact requested, 30 chars]"
    assert "abc" not in notice.request_content


def test_a_blank_summary_is_refused_before_it_replaces_the_history() -> None:
    with pytest.raises(ValueError, match="needs a summary"):
        meiva.self.compact(" \n")
