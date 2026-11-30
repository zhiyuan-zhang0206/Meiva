import pytest

from agent.ownership.audit_payloads import admitted_payload, settled_payload


@pytest.mark.parametrize("previous", ["idling", "running"])
def test_an_admission_audits_the_status_the_row_was_in(previous: str) -> None:
    assert admitted_payload(previous) == {"from": previous, "to": "running"}


def test_a_settle_audits_running_to_idling() -> None:
    assert settled_payload() == {"from": "running", "to": "idling"}
