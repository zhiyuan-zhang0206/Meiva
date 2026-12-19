from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.agents.birth.harness import HarnessProbe, probe_local_harnesses, resolve_birth_harness
from base.agents.model.harness_models import CatalogProbeResult
from base.api_contracts.agent_contract import ForkHarnessMismatch, Harness

_NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


class _ForkCursor:
    def __init__(self, harness: Harness, machine: str) -> None:
        self._row = (harness.value, machine)

    def execute(self, query: str, params: tuple[object, ...], /) -> object:
        assert query == "SELECT harness, machine FROM agents_meta WHERE id = %s"
        assert params == (7,)
        return None

    def fetchone(self) -> tuple[str, str]:
        return self._row


@pytest.mark.parametrize(
    ("harness", "same_machine_allowed", "cross_machine_allowed"),
    [
        (Harness.MEIVA, True, True),
        (Harness.CLAUDE_CODE, True, False),
        (Harness.CODEX, True, False),
        (Harness.ANTIGRAVITY, False, False),
    ],
)
@pytest.mark.parametrize("cross_machine", [False, True], ids=["same-machine", "cross-machine"])
def test_fork_locality_by_harness(
    harness: Harness,
    same_machine_allowed: bool,
    cross_machine_allowed: bool,
    cross_machine: bool,
) -> None:
    target_machine = "air" if cross_machine else "mini"
    allowed = cross_machine_allowed if cross_machine else same_machine_allowed
    cursor = _ForkCursor(harness, machine="mini")

    if allowed:
        assert resolve_birth_harness(cursor, None, 7, machine=target_machine) == harness.value
        return

    with pytest.raises(ForkHarnessMismatch) as error:
        _ = resolve_birth_harness(cursor, None, 7, machine=target_machine)
    if harness is Harness.ANTIGRAVITY:
        assert "no supported fork entry" in str(error.value)
    else:
        assert f"onto machine {target_machine!r}" in str(error.value)


def _stub_model_prober(
    harness: Harness,
    binary: str,
    *,
    home: Path,
    environment: dict[str, str],
    agy_stdout: str | None = None,
) -> CatalogProbeResult:
    del harness, binary, home, environment, agy_stdout
    return CatalogProbeResult(models=())


@pytest.mark.parametrize("harness", list(Harness))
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
