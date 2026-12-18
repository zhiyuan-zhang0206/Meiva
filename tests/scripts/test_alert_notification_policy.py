from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_ALERTING = Path(__file__).resolve().parents[2] / "deploy/lgtm/config/grafana"
_CONTACT = _ALERTING / "provisioning/alerting/contact.yml"
_RETIRED_RECEIVERS = ["meiva-alerts-webhook", "meiva-agent-webhook", "meiva-alerts-telegram"]


def _document() -> dict[str, Any]:
    return yaml.safe_load(_CONTACT.read_text(encoding="utf-8"))


# meiva:note
# Grafana alerts have no receiver (2026-12-18): the shipped tree provisions no contact point and no
# policy, so Grafana's own default policy applies.
def test_no_receiver_or_policy_is_provisioned() -> None:
    document = _document()
    assert "contactPoints" not in document
    assert "policies" not in document


# meiva:note
# A station provisioned by an earlier release keeps that receiver and the policy tree that routes
# to it until a file deletes them; the reset comes first in Grafana's order, so the delete is not
# refused as a receiver still in use.
def test_the_retired_receivers_are_deleted_and_the_policy_tree_reset() -> None:
    document = _document()
    assert document["resetPolicies"] == [1]
    assert document["deleteContactPoints"] == [
        {"orgId": 1, "uid": uid} for uid in _RETIRED_RECEIVERS
    ]
