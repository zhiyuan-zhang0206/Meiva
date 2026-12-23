from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.domain.birth.harness import HarnessProbe, probe_local_harnesses
from meiva_meta_harness.domain.model.harness_models import CatalogProbeResult

_NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _stub_model_prober(
    harness: Harness,
    binary: str,
    *,
    user_home: Path,
    environment: dict[str, str],
    agy_stdout: str | None = None,
) -> CatalogProbeResult:
    del harness, binary, user_home, environment, agy_stdout
    return CatalogProbeResult(models=())


@pytest.mark.parametrize("harness", [Harness.MEIVA, Harness.CODEX])
def test_probe_local_harnesses_returns_the_built_in_row_and_external_probe_rows(
    harness: Harness, tmp_path: Path
) -> None:
    rows = probe_local_harnesses(
        tmp_path,
        str(tmp_path / "empty-bin"),
        (),
        now=_NOW,
        environ={"HOME": str(tmp_path)},
        model_prober=_stub_model_prober,
    )
    assert [row.harness for row in rows] == list(Harness)
    row = {candidate.harness: candidate for candidate in rows}[harness]
    if harness is Harness.MEIVA:
        assert row == HarnessProbe(
            harness, "available", "built-in runtime; needs no external CLI or login"
        )
    else:
        assert row.harness is harness
        assert row.status == "unavailable"
        assert row.binary is None
        assert row.models == ()
        assert "command was not found" in row.reason
