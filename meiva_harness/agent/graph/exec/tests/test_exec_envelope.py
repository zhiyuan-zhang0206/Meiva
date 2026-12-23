from pathlib import Path

from meiva_harness.agent.graph.exec._child_boundary import (
    payload_without_envelope,
)
from meiva_harness.agent.graph.exec._subprocess import read_result_envelope


def test_a_watchdog_exit_without_an_envelope_reads_as_an_unsignalled_timeout() -> None:
    payload = payload_without_envelope(124)

    assert payload is not None
    assert (payload.kind, payload.exc_type) == ("timed_out", "TimeoutError")
    assert payload.exc_msg is not None and "watchdog" in payload.exc_msg


def test_a_missing_envelope_after_any_other_exit_has_neither_payload_nor_error(
    tmp_path: Path,
) -> None:
    assert read_result_envelope(tmp_path / "absent.json", -9) == (None, None)


def test_a_malformed_envelope_comes_back_as_an_error_instead_of_a_guessed_outcome(
    tmp_path: Path,
) -> None:
    path = tmp_path / "res.json"
    path.write_text('{"v": 1, "kind": "exploded"}', encoding="utf-8")

    payload, error = read_result_envelope(path, 0)

    assert payload is None
    assert error is not None and error.startswith("exec result envelope could not be decoded:")
