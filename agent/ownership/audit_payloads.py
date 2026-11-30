from __future__ import annotations


# meiva:note
# The audit payload of a `status_change` the ownership layer records, by what happened: the host
# admitted a turn on the previous state, or a turn closed and the row settled to idling.
def admitted_payload(previous_status: str) -> dict[str, object]:
    return {"from": previous_status, "to": "running"}


def settled_payload() -> dict[str, object]:
    return {"from": "running", "to": "idling"}
