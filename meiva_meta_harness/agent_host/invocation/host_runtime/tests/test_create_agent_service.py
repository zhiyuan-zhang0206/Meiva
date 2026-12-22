"""Host runtime tests for create-agent options merging, remote routing, and user bindings."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.arp.jsonl import ModelCatalogView, dump_frame
from base.api_contracts.harness.model.model_catalog import ModelSpec, ModelTuning
from base.api_contracts.host.create_agent import (
    CreateAgentHarnessOption,
    CreateAgentMachineOptions,
    CreateAgentModelOption,
    CreateAgentResult,
    CreateAgentSubmission,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.callers import (
    ExternalCaller,
    UserCaller,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.bindings import (
    USER_BINDINGS,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
    invoke_user,
    user_endpoint,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    HarnessRestartCatalogue,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.create_agent import (
    HostCreateAgentService,
)
from meiva_meta_harness.host.net.read_snapshot import PeerRead

_AGENT = UUID("0190a000-0000-7000-8000-000000000777")


class _FakeCatalogue:
    async def inspect_all(self, *, birth_enabled: bool):
        assert birth_enabled is False
        return (
            CreateAgentHarnessOption(
                harness=Harness.CLAUDE_CODE,
                launchable=True,
                models=(
                    CreateAgentModelOption(
                        id="claude-sonnet-4-6",
                        reasoning_effort_options=("low", "high"),
                        reasoning_effort_default="high",
                    ),
                ),
            ),
        )

    async def validate_creation(self, harness: Harness, model: str, effort: str | None):
        del harness
        return model, effort


def _make_service(remote_calls: list[tuple[str, CreateAgentSubmission]]) -> HostCreateAgentService:
    async def pull_peers(nodes: frozenset[str]):
        assert nodes == frozenset({"offline", "peer-a"})
        return PeerRead(
            replies={
                "peer-a": CreateAgentMachineOptions(
                    node="peer-a",
                    state="responding",
                    harnesses=(
                        CreateAgentHarnessOption(
                            harness=Harness.CODEX,
                            launchable=True,
                            models=(
                                CreateAgentModelOption(
                                    id="gpt-5.4",
                                    reasoning_effort_options=("high",),
                                    reasoning_effort_default="high",
                                ),
                            ),
                        ),
                    ),
                )
            },
            unavailable_hosts=("offline",),
        )

    async def create_remote(node: str, submission: CreateAgentSubmission) -> CreateAgentResult:
        remote_calls.append((node, submission))
        return CreateAgentResult(
            agent=_AGENT,
            alias=42,
            node=node,
            harness=submission.harness,
            model=submission.model,
            reasoning_effort=submission.reasoning_effort,
            label=submission.label or None,
        )

    return HostCreateAgentService(
        node="mini",
        known_hosts=frozenset({"mini", "peer-a", "offline"}),
        catalogue=_FakeCatalogue(),  # type: ignore[arg-type]
        birth_service=None,
        pull_peers=pull_peers,
        create_remote=create_remote,
    )


async def test_user_create_agent_bindings_reject_non_user_principal() -> None:
    row = {item.key: item for item in USER_BINDINGS}["user_create_agent"]
    assert row.user is not None
    service = user_endpoint(UserAccess())
    status, body, _ = await invoke_user(
        service,
        ExternalCaller(str(_AGENT)),
        row.user.action,
        row.user.request,
        row.user.call,
        b"{}",
        None,
    )
    assert status == 403
    assert json.loads(body) == {"error": "user principal required"}
    assert isinstance(UserCaller("mini"), UserCaller)


async def test_create_agent_service_merges_peer_options() -> None:
    svc = _make_service([])
    status, raw, _ = await svc.list_options()
    assert status == 200
    payload = cast(dict[str, object], json.loads(raw))
    machines = cast(list[dict[str, object]], payload["machines"])
    assert [m["node"] for m in machines] == ["mini", "offline", "peer-a"]
    assert machines[0]["local"] is True
    assert machines[1]["state"] == "unavailable"
    assert machines[2]["state"] == "responding"
    assert payload["unavailable_hosts"] == ["offline"]


async def test_create_agent_service_routes_remote_and_rejects_unknown_or_disabled() -> None:
    remote_calls: list[tuple[str, CreateAgentSubmission]] = []
    svc = _make_service(remote_calls)

    bad_status, bad_raw, _ = await svc.create(
        CreateAgentSubmission(machine="unknown", harness=Harness.CODEX, model="gpt-5.4")
    )
    assert bad_status == 400
    assert "Unknown machine" in json.loads(bad_raw)["error"]

    ok_status, ok_raw, _ = await svc.create(
        CreateAgentSubmission(
            machine="peer-a",
            harness=Harness.CODEX,
            model="gpt-5.4",
            reasoning_effort="high",
            label="",
        )
    )
    assert ok_status == 201
    created = cast(dict[str, object], json.loads(ok_raw))
    assert created["node"] == "peer-a"
    assert created["label"] is None
    assert len(remote_calls) == 1
    assert remote_calls[0][0] == "peer-a"

    local_status, local_raw, _ = await svc.create(
        CreateAgentSubmission(
            machine="mini", harness=Harness.CLAUDE_CODE, model="claude-sonnet-4-6"
        )
    )
    assert local_status == 503
    assert "not enabled" in json.loads(local_raw)["error"]


def _meiva_catalog() -> ModelCatalogView:
    efforts = ("low", "medium", "high")
    return ModelCatalogView(
        version=2,
        type="model_catalog",
        models={
            "claude-current": ModelSpec(
                "anthropic",
                spawnable=True,
                effort_levels=efforts,
                tuning=ModelTuning(reasoning_effort="medium"),
            ),
            "claude-old": ModelSpec(
                "anthropic",
                spawnable=True,
                superseded_by="claude-current",
                effort_levels=efforts,
                tuning=ModelTuning(reasoning_effort="high"),
            ),
            "embedding-only": ModelSpec("openai"),
        },
        vision_prefixes={},
        credentials={"claude-current": "ANTHROPIC_API_KEY", "claude-old": "ANTHROPIC_API_KEY"},
    )


def _meiva_catalogue(tmp_path: Path, *, script: str | None) -> HarnessRestartCatalogue:
    executable = None
    if script is not None:
        executable = tmp_path / "meiva-harness"
        _ = executable.write_text(f"#!/bin/sh\ncat >/dev/null\n{script}\n", encoding="utf-8")
        executable.chmod(0o755)
    return HarnessRestartCatalogue(
        HostConfig(node="mini", cluster="fixture", port=1, meiva_harness_executable=executable),
        tmp_path,
        host_home=tmp_path,
        meiva_home=tmp_path,
        environ={},
        meiva_harness_environ={"PATH": "/usr/bin:/bin"},
        clock=lambda: datetime(2026, 12, 22, tzinfo=UTC),
        uid=os.geteuid(),
    )


async def test_meiva_create_options_offer_the_harness_model_catalog(tmp_path: Path) -> None:
    frame = tmp_path / "catalog.jsonl"
    _ = frame.write_bytes(dump_frame(_meiva_catalog()))
    catalogue = _meiva_catalogue(tmp_path, script=f"cat '{frame}'")

    option = await catalogue.inspect(Harness.MEIVA)

    assert option == CreateAgentHarnessOption(
        harness=Harness.MEIVA,
        launchable=True,
        models=(
            CreateAgentModelOption(
                id="claude-current",
                reasoning_effort_options=("low", "medium", "high"),
                reasoning_effort_default="medium",
            ),
        ),
    )
    assert await catalogue.validate_creation(Harness.MEIVA, "claude-current", "high") == (
        "claude-current",
        "high",
    )
    with pytest.raises(ValueError, match="not available"):
        _ = await catalogue.validate_creation(Harness.MEIVA, "claude-old", "high")
    with pytest.raises(ValueError, match="requires a reasoning effort"):
        _ = await catalogue.validate_creation(Harness.MEIVA, "claude-current", None)


async def test_meiva_create_options_fail_closed_without_a_readable_catalog(
    tmp_path: Path,
) -> None:
    missing = await _meiva_catalogue(tmp_path / "missing", script=None).inspect(Harness.MEIVA)
    assert missing == CreateAgentHarnessOption(
        harness=Harness.MEIVA, launchable=False, reason="Not configured on this host"
    )

    broken_home = tmp_path / "broken"
    broken_home.mkdir()
    broken = await _meiva_catalogue(broken_home, script="exit 3").inspect(Harness.MEIVA)
    assert broken == CreateAgentHarnessOption(
        harness=Harness.MEIVA, launchable=False, reason="Model catalog could not be read"
    )
    with pytest.raises(ValueError, match="Model catalog could not be read"):
        _ = await _meiva_catalogue(broken_home, script="exit 3").validate_creation(
            Harness.MEIVA, "claude-current", "high"
        )

    disabled = await _meiva_catalogue(broken_home, script="exit 3").inspect_all(birth_enabled=False)
    assert {row.reason for row in disabled} == {"Agent creation is not enabled on this host"}
