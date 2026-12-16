# meiva:note
# `meiva/self/lifecycle_plans.py` unit tests: whether the harness a process runs under may take a
# lifecycle action (on the context, an attached capture and the stored row), whether the caller is
# an attached controller, the overlay a restart stores with the receipt of a withdrawn model, and
# the texts of a compaction. Asserted by value; compaction against a real database is covered by
# `meiva/tests/failures/test_self_compact_publish.py`.
# meiva:link meiva/self/README.md

from __future__ import annotations

from dataclasses import replace

import pytest

from base.packages.tests.model_catalog import add_models as add_models
from base.packages.tests.model_catalog import model_catalog as model_catalog
from meiva.self.lifecycle_plans import (
    HarnessFacts,
    compact_notice,
    harness_refusal,
    stored_harness_refusal,
)

_NATIVE = HarnessFacts(
    context_harness="meiva", capture_attached=False, capture_registered_harness=None
)


@pytest.mark.parametrize("action", ["attach", "compact"])
def test_the_native_harness_may_take_every_action(action: str) -> None:
    assert harness_refusal(action, _NATIVE) is None


@pytest.mark.parametrize("action", ["attach", "compact"])
def test_an_external_harness_context_is_refused_the_actions_the_native_loop_owns(
    action: str,
) -> None:
    facts = replace(_NATIVE, context_harness="claude-code")
    refused = harness_refusal(action, facts)
    assert refused is not None
    assert f"meiva.self.{action}()" in refused
    assert "'claude-code'" in refused


def test_the_attach_refusal_points_an_external_harness_to_its_own_read_tools() -> None:
    refused = harness_refusal("attach", replace(_NATIVE, context_harness="codex"))
    assert refused is not None
    assert "read tools" in refused


def test_an_attached_capture_is_judged_on_the_harness_it_registered() -> None:
    facts = replace(_NATIVE, capture_attached=True, capture_registered_harness="codex")
    refused = harness_refusal("compact", facts)
    assert refused is not None
    assert "'codex'" in refused


def test_an_attached_capture_that_registered_no_harness_is_external() -> None:
    facts = replace(_NATIVE, capture_attached=True, capture_registered_harness=None)
    refused = harness_refusal("compact", facts)
    assert refused is not None
    assert "'external'" in refused


def test_a_capture_that_is_not_attached_is_not_judged() -> None:
    facts = replace(_NATIVE, capture_attached=False, capture_registered_harness="codex")
    assert harness_refusal("compact", facts) is None


def test_the_context_is_judged_before_the_capture() -> None:
    facts = HarnessFacts("claude-code", capture_attached=True, capture_registered_harness="codex")
    refused = harness_refusal("compact", facts)
    assert refused is not None
    assert "'claude-code'" in refused
    assert "'codex'" not in refused


def test_a_missing_row_refuses_nothing() -> None:
    assert stored_harness_refusal("compact", None) is None


def test_the_stored_harness_is_judged_like_the_others() -> None:
    assert stored_harness_refusal("compact", ("meiva",)) is None
    refused = stored_harness_refusal("compact", ("codex",))
    assert refused is not None
    assert "'codex'" in refused


def test_a_row_with_no_harness_is_judged_by_its_text() -> None:
    refused = stored_harness_refusal("compact", (None,))
    assert refused is not None
    assert "'None'" in refused


def test_a_compaction_reports_only_the_length_of_its_summary() -> None:
    notice = compact_notice("abc" * 10)
    assert notice.audit_payload == {"compact_kind": "summary", "length": 30}
    assert notice.request_content == "[compact requested, 30 chars]"
    assert "abc" not in notice.request_content
