from pathlib import Path

import pytest

from meiva_harness.agent.execution.protocol import ResultPayload, write_result
from meiva_harness.agent.graph.exec._child_boundary import (
    payload_without_envelope,
    result_from_payload,
)
from meiva_harness.agent.graph.exec._result import ExecChildError, ExecCrashed
from meiva_harness.agent.graph.exec._subprocess import read_result_envelope


def test_a_watchdog_exit_without_an_envelope_reads_as_an_unsignalled_timeout() -> None:
    payload = payload_without_envelope(124)

    assert payload is not None
    assert (payload.kind, payload.exc_type) == ("timed_out", "TimeoutError")
    assert payload.exc_msg is not None and "watchdog" in payload.exc_msg


@pytest.mark.parametrize("returncode", [None, 0, 1, -9])
def test_any_other_exit_without_an_envelope_is_left_to_the_callers_flags(
    returncode: int | None,
) -> None:
    assert payload_without_envelope(returncode) is None


def test_a_written_envelope_is_read_back(tmp_path: Path) -> None:
    path = tmp_path / "res.json"
    write_result(path, ResultPayload(kind="done", code_reached=True))

    payload, error = read_result_envelope(path, 0)

    assert error is None
    assert payload is not None and (payload.kind, payload.code_reached) == ("done", True)


def test_a_missing_envelope_after_a_watchdog_exit_is_the_watchdog_payload(tmp_path: Path) -> None:
    payload, error = read_result_envelope(tmp_path / "absent.json", 124)

    assert error is None
    assert payload is not None and payload.kind == "timed_out"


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


@pytest.mark.parametrize(
    ("returncode", "expected_detail"),
    [
        (0, "returncode=0; SIGKILLed, watchdog, or the agent's own os._exit"),
        (99, "returncode=99; SIGKILLed, watchdog, or the agent's own os._exit"),
        (-9, "returncode=-9 [SIGKILL]; SIGKILLed, watchdog, or the agent's own os._exit"),
        (-11, "returncode=-11 [SIGSEGV]; SIGKILLed, watchdog, or the agent's own os._exit"),
        (-999, "returncode=-999; SIGKILLed, watchdog, or the agent's own os._exit"),
    ],
)
def test_missing_envelope_crash_includes_returncode_and_signal_name(
    returncode: int, expected_detail: str
) -> None:
    result = result_from_payload(
        "",
        None,
        cancelled=False,
        timed_out=False,
        returncode=returncode,
    )

    assert isinstance(result, ExecCrashed)
    assert isinstance(result.exc, ExecChildError)
    assert result.exc.exc_type == "exec_subprocess_aborted"
    assert result.exc.exc_msg == (
        f"the exec child exited without writing a result envelope ({expected_detail})"
    )


def test_missing_envelope_crash_without_returncode_omits_none_text() -> None:
    result = result_from_payload("", None, cancelled=False, timed_out=False, returncode=None)

    assert isinstance(result, ExecCrashed)
    assert isinstance(result.exc, ExecChildError)
    assert result.exc.exc_type == "exec_subprocess_aborted"
    assert result.exc.exc_msg == (
        "the exec child exited without writing a result envelope "
        "(SIGKILLed, watchdog, or the agent's own os._exit)"
    )
    assert "None" not in str(result.exc)
    assert "returncode=" not in str(result.exc)
