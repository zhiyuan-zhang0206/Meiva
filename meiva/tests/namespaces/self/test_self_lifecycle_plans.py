# meiva:note
# `meiva/self/lifecycle_plans.py` unit tests: whether the harness a process runs under may take a
# lifecycle action (on the context and the stored row), the overlay a restart stores with the receipt of a withdrawn model, and
# the texts of a compaction. Asserted by value; compaction against a real database is covered by
# `meiva/tests/failures/test_self_compact_publish.py`.
# meiva:link meiva/self/README.md

from __future__ import annotations

import pytest

from base.packages.tests.model_catalog import add_models as add_models
from base.packages.tests.model_catalog import model_catalog as model_catalog
from meiva.sdk_surface.pure.caller.identity_plan import native_harness_refusal
from meiva.self.lifecycle_plans import (
    compact_notice,
    stored_harness_refusal,
)


@pytest.mark.parametrize("action", ["attach", "compact"])
def test_the_native_harness_may_take_every_action(action: str) -> None:
    assert native_harness_refusal("meiva", action) is None


@pytest.mark.parametrize("action", ["attach", "compact"])
def test_an_external_harness_context_is_refused_the_actions_the_native_loop_owns(
    action: str,
) -> None:
    refused = native_harness_refusal("claude-code", action)
    assert refused is not None
    assert f"meiva.self.{action}()" in refused
    assert "'claude-code'" in refused


def test_the_attach_refusal_points_an_external_harness_to_its_own_read_tools() -> None:
    refused = native_harness_refusal("codex", "attach")
    assert refused is not None
    assert "read tools" in refused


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
