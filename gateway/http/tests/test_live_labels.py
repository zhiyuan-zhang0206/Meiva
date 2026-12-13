from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import AGENT, OTHER_AGENT
from gateway.http.live_labels import LiveChatLabels

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def _manifest(home: Path, rows: list[dict[str, str]]) -> Path:
    path = home / "live-labels.json"
    _ = path.write_text(json.dumps({"agents": rows}))
    path.chmod(0o600)
    return path


def test_labels_follow_only_the_same_uuid_and_alias(tmp_path: Path) -> None:
    approved = {"agent": str(AGENT), "alias": "42", "label": "Current display name"}
    file = _manifest(tmp_path, [approved])
    decoration = LiveChatLabels.load(tmp_path, file, euid=file.stat().st_uid)
    actual = {
        "agent": str(AGENT),
        "alias": "42",
        "node": "mini",
        "generation": 7,
        "capabilities": {"submit": False, "stop": True},
    }
    for agent, alias in ((str(AGENT), "42"), (str(AGENT), "43"), (str(OTHER_AGENT), "42")):
        row = {**actual, "agent": agent, "alias": alias}
        input_roster = _VALUES.dump_json({"agents": [row]})
        output = _VALUES.validate_json(decoration.apply(input_roster))
        expected = (
            {**row, "label": approved["label"]} if (agent, alias) == (str(AGENT), "42") else row
        )
        assert output == {"agents": [expected]}
    assert decoration.apply(b'{"agents":[]}') == b'{"agents":[]}'


def test_labels_refuse_unapproved_file_types_and_identity_conflicts(tmp_path: Path) -> None:
    row = {"agent": str(AGENT), "alias": "42", "label": "Current display name"}
    file = _manifest(tmp_path, [row, {**row, "agent": str(OTHER_AGENT)}])
    euid = file.stat().st_uid
    with pytest.raises(ValueError, match="unique"):
        _ = LiveChatLabels.load(tmp_path, file, euid=euid)
    file = _manifest(tmp_path, [row])
    link = tmp_path / "labels-link"
    link.symlink_to(file)
    with pytest.raises(OSError):
        _ = LiveChatLabels.load(tmp_path, link, euid=euid)
    file.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        _ = LiveChatLabels.load(tmp_path, file, euid=euid)
