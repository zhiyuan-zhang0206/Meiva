from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import AGENT, OTHER_AGENT
from gateway.http.live_labels import LiveChatLabels

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def _manifest(home: Path, rows: list[dict[str, JsonValue]]) -> Path:
    path = home / "live-labels.json"
    _ = path.write_text(json.dumps({"agents": rows}))
    path.chmod(0o600)
    return path


def test_metadata_follows_only_the_same_uuid_alias_and_owner(tmp_path: Path) -> None:
    facts: dict[str, JsonValue] = {
        "label": "Current display name",
        "llm_model": "Current model",
        "reasoning_effort": "medium",
        "spawned_at": "2026-08-29T11:22:33Z",
        "parent_alias": "228",
        "ancestors": [{"alias": "228", "label": "Parent"}],
    }
    approved = {"agent": str(AGENT), "alias": "405", "node": "mini", **facts}
    file = _manifest(tmp_path, [approved])
    decoration = LiveChatLabels.load(tmp_path, file, euid=file.stat().st_uid)
    actual: dict[str, JsonValue] = {
        "agent": str(AGENT),
        "alias": "405",
        "node": "mini",
        "generation": 7,
        "capabilities": {"submit": False, "stop": True},
        "owner_model": {"model": "Verified Owner model", "reasoning_effort": None},
    }
    for agent, alias, node in (
        (str(AGENT), "405", "mini"),
        (str(AGENT), "43", "mini"),
        (str(OTHER_AGENT), "405", "mini"),
        (str(AGENT), "405", "air"),
    ):
        row = {**actual, "agent": agent, "alias": alias, "node": node}
        input_roster = _VALUES.dump_json({"agents": [row]})
        output = _VALUES.validate_json(decoration.apply(input_roster))
        expected = {**row, **facts} if (agent, alias, node) == (str(AGENT), "405", "mini") else row
        assert output == {"agents": [expected]}
    assert decoration.apply(b'{"agents":[]}') == b'{"agents":[]}'


def test_labels_refuse_unapproved_file_types_and_identity_conflicts(tmp_path: Path) -> None:
    row: dict[str, JsonValue] = {
        "agent": str(AGENT),
        "alias": "42",
        "node": "mini",
        "label": "Current display name",
    }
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


def test_metadata_rejects_invalid_ancestry_and_creation_time(tmp_path: Path) -> None:
    row: dict[str, JsonValue] = {"agent": str(AGENT), "alias": "405", "node": "mini"}
    for facts in (
        {"parent_alias": "405"},
        {"parent_alias": "228", "ancestors": [{"alias": "229"}]},
        {"parent_alias": "228", "ancestors": [{"alias": "228"}, {"alias": "405"}]},
        {"spawned_at": "2026-08-29T11:22:33+01:00"},
    ):
        invalid = _VALUES.validate_python({**row, **facts})
        file = _manifest(tmp_path, [invalid])
        with pytest.raises(ValueError):
            _ = LiveChatLabels.load(tmp_path, file, euid=file.stat().st_uid)
