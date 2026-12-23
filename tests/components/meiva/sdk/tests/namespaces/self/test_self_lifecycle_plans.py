# meiva:note
# `meiva/self/lifecycle_plans.py` unit tests: whether the harness a process runs under may take a
# lifecycle action (on the context and the stored row), the overlay a restart stores with the receipt of a withdrawn model, and
# the texts of a compaction. Asserted by value; compaction against a real database is covered by
# `meiva/tests/failures/test_self_compact_publish.py`.
# meiva:link meiva/self/README.md

from __future__ import annotations

import pytest

import meiva
from meiva_harness.lm.tests.packages.model_catalog import add_models as add_models
from meiva_harness.lm.tests.packages.model_catalog import model_catalog as model_catalog


def test_a_blank_summary_is_refused_before_it_replaces_the_history() -> None:
    with pytest.raises(ValueError, match="needs a summary"):
        meiva.self.compact(" \n")
