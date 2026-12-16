from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_ALERTING = Path(__file__).resolve().parents[2] / "deploy/lgtm/config/grafana"
_CONTACT = _ALERTING / "provisioning/alerting/contact.yml"


def _document() -> dict[str, Any]:
    return yaml.safe_load(_CONTACT.read_text(encoding="utf-8"))


def _policy() -> dict[str, Any]:
    (policy,) = _document()["policies"]
    return policy


def test_the_only_receiver_is_the_gateway_webhook() -> None:
    contacts = {c["name"]: c for c in _document()["contactPoints"]}
    assert list(contacts) == ["meiva-alerts-webhook"]
    (receiver,) = contacts["meiva-alerts-webhook"]["receivers"]
    assert receiver["type"] == "webhook"
    assert receiver["disableResolveMessage"] is False
    policy = _policy()
    assert policy["receiver"] == "meiva-alerts-webhook"
    assert policy["matchers"] == []
    assert "routes" not in policy


def test_instances_of_one_rule_are_merged_into_one_notification_group() -> None:
    policy = _policy()
    assert policy["group_by"] == ["alertname"]
    assert (policy["group_wait"], policy["group_interval"], policy["repeat_interval"]) == (
        "30s",
        "5m",
        "4h",
    )


def test_retired_receivers_are_removed() -> None:
    assert _document()["deleteContactPoints"] == [{"orgId": 1, "uid": "meiva-alerts-telegram"}]
