from __future__ import annotations

import pytest

from scripts.ci.helper_smoke import signing_smoke as smoke


@pytest.mark.parametrize(
    ("returncode", "text", "expected", "failure"),
    [
        (
            0,
            'Executable=/x\n# designated => identifier "com.meiva.permissions-helper" '
            'and certificate root = H"ab"',
            'certificate root = H"',
            None,
        ),
        (
            1,
            "code object is not signed at all",
            'certificate root = H"',
            "designated requirement readback failed",
        ),
        (
            0,
            "identifier com.meiva.helper",
            'certificate root = H"',
            "readback has no 'certificate root = H\"'",
        ),
    ],
)
def test_readback_failure_names_what_is_missing(
    returncode: int, text: str, expected: str, failure: str | None
) -> None:
    problem = smoke.readback_failure("designated requirement", returncode, text, expected)
    if failure is None:
        assert problem is None
    else:
        assert problem is not None and failure in problem


# meiva:note
# `converge` is a command of the script: the golden-image build runs it in the guest VM.
def test_converge_is_a_command_of_the_script() -> None:
    with pytest.raises(SystemExit) as shown:
        smoke.main(["converge", "-h"])
    assert shown.value.code == 0
