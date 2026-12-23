# meiva:note
# Unknown errors retain identity and never enter retry waiting, even with a provider cause.
# meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md

from pathlib import Path

import pytest

from meiva_harness.lm.tests.packages.lm.providers.lm_process import run_fail_fast


@pytest.mark.parametrize("provider_cause", [False, True])
def test_unknown_runnable_error_is_not_retried_or_wrapped(
    tmp_path: Path,
    provider_cause: bool,
) -> None:
    run_fail_fast(tmp_path, "TypeError", str(provider_cause))
