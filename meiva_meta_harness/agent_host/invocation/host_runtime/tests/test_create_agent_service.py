"""Host runtime tests for create-agent options merging, remote routing, and user bindings."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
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
from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    CREATION_DISABLED,
    CatalogueUnreadError,
    HarnessRestartCatalogue,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import sdk_refusal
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
        version=3,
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


def _meiva_catalogue(
    tmp_path: Path,
    *,
    script: str | None,
    antigravity: Path | None = None,
    credentials_file: Path | None = None,
) -> HarnessRestartCatalogue:
    executable = None
    if script is not None:
        executable = tmp_path / "meiva-harness"
        _ = executable.write_text(f"#!/bin/sh\ncat >/dev/null\n{script}\n", encoding="utf-8")
        executable.chmod(0o755)
    return HarnessRestartCatalogue(
        HostConfig(
            node="mini",
            cluster="fixture",
            port=1,
            meiva_harness_executable=executable,
            antigravity=antigravity,
            credentials_file=credentials_file,
        ),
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


async def test_create_options_name_the_credential_a_model_lacks(tmp_path: Path) -> None:
    frame = tmp_path / "catalog.jsonl"
    _ = frame.write_bytes(dump_frame(_meiva_catalog()))
    key = tmp_path / "credentials.txt"
    _ = key.write_text("OPENAI_API_KEY=fixture\n")
    key.chmod(0o600)
    catalogue = _meiva_catalogue(tmp_path, script=f"cat '{frame}'", credentials_file=Path(key.name))

    async def meiva() -> CreateAgentHarnessOption:
        options = await catalogue.inspect_all(birth_enabled=True)
        return next(option for option in options if option.harness is Harness.MEIVA)

    assert [entry.missing_credential for entry in (await meiva()).models] == ["ANTHROPIC_API_KEY"]
    # The file is read each time, while the model list is still the cached one.
    _ = key.write_text("ANTHROPIC_API_KEY=fixture\n")
    assert [entry.missing_credential for entry in (await meiva()).models] == [None]
    key.unlink()
    unreadable = await meiva()
    assert not unreadable.launchable
    assert str(unreadable.reason).startswith("Credentials could not be read: credentials file")


async def test_a_model_check_names_what_is_available_instead(tmp_path: Path) -> None:
    frame = tmp_path / "catalog.jsonl"
    _ = frame.write_bytes(dump_frame(_meiva_catalog()))
    agy = tmp_path / "agy"
    _ = agy.write_text("#!/bin/sh\necho 'gemini-3.1-pro-high  Gemini fixture'\n")
    agy.chmod(0o755)
    key = tmp_path / "credentials.txt"
    _ = key.write_text("")
    key.chmod(0o600)
    catalogue = _meiva_catalogue(
        tmp_path, script=f"cat '{frame}'", antigravity=agy, credentials_file=Path(key.name)
    )

    with pytest.raises(ValueError, match=r"^Machine mini has no ANTHROPIC_API_KEY, which model"):
        _ = await catalogue.check_model(Harness.MEIVA, "claude-current", "high")
    # A refusal offers only what this machine has the credential for, also on another harness.
    for harness, model, answer in (
        (Harness.MEIVA, "claude-old", "It has no credential for any model."),
        (Harness.ANTIGRAVITY, "claude-current", "Available: gemini-3.1-pro."),
    ):
        with pytest.raises(ValueError, match=f"does not offer model '{model}'. {answer}$"):
            _ = await catalogue.check_model(harness, model, None)
    _ = key.write_text("ANTHROPIC_API_KEY=fixture\n")
    for effort in ("high", None):
        checked = await catalogue.check_model(Harness.MEIVA, "claude-current", effort)
        assert checked == ("claude-current", effort)

    async def refusal(harness: Harness, model: str, effort: str | None) -> str:
        with pytest.raises(ValueError) as refused:
            _ = await catalogue.check_model(harness, model, effort)
        return str(refused.value)

    assert await refusal(Harness.MEIVA, "claude-old", "high") == (
        "meiva on machine mini does not offer model 'claude-old'. Available: claude-current."
    )
    assert await refusal(Harness.MEIVA, "claude-current", "xhigh") == (
        "Model claude-current on meiva does not support reasoning effort 'xhigh'. "
        "Available: low, medium, high."
    )
    assert await refusal(Harness.MEIVA, "gemini-3.1-pro", None) == (
        "meiva on machine mini does not offer model 'gemini-3.1-pro'. Available: claude-current. "
        "gemini-3.1-pro runs on antigravity: name that harness to use it."
    )
    assert await refusal(Harness.CODEX, "claude-current", None) == (
        "codex cannot run on machine mini: Not configured on this host."
    )


async def test_meiva_create_options_fail_closed_without_a_readable_catalog(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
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
    assert "Meiva Harness model catalog could not be read from" in caplog.text
    with pytest.raises(ValueError, match="Model catalog could not be read"):
        _ = await _meiva_catalogue(broken_home, script="exit 3").check_model(
            Harness.MEIVA, "claude-current", "high"
        )

    disabled = await _meiva_catalogue(broken_home, script="exit 3").inspect_all(birth_enabled=False)
    assert {row.reason for row in disabled} == {CREATION_DISABLED}


async def test_catalogue_caches_for_15_minutes_and_refusal_hints_skip_cold_probes(
    tmp_path: Path,
) -> None:
    frame = tmp_path / "catalog.jsonl"
    _ = frame.write_bytes(dump_frame(_meiva_catalog()))
    meiva_calls = tmp_path / "meiva-calls"
    agy_calls = tmp_path / "agy-calls"
    meiva_bin = tmp_path / "meiva-harness"
    _ = meiva_bin.write_text(
        f"#!/bin/sh\necho x >> '{meiva_calls}'\ncat >/dev/null\ncat '{frame}'\n",
        encoding="utf-8",
    )
    meiva_bin.chmod(0o755)
    agy_bin = tmp_path / "agy"
    _ = agy_bin.write_text(
        f"#!/bin/sh\necho x >> '{agy_calls}'\necho 'gemini-3.1-pro-high  Gemini fixture'\n",
        encoding="utf-8",
    )
    agy_bin.chmod(0o755)
    key = tmp_path / "credentials.txt"
    _ = key.write_text("ANTHROPIC_API_KEY=fixture\n", encoding="utf-8")
    key.chmod(0o600)
    now = datetime(2026, 12, 22, tzinfo=UTC)
    catalogue = HarnessRestartCatalogue(
        HostConfig(
            node="mini",
            cluster="fixture",
            port=1,
            meiva_harness_executable=meiva_bin,
            antigravity=agy_bin,
            credentials_file=Path(key.name),
        ),
        tmp_path,
        host_home=tmp_path,
        meiva_home=tmp_path,
        environ={},
        meiva_harness_environ={"PATH": "/usr/bin:/bin"},
        clock=lambda: now,
        uid=os.geteuid(),
    )

    _ = await catalogue.inspect(Harness.MEIVA)
    now += timedelta(minutes=14, seconds=59)
    _ = await catalogue.inspect(Harness.MEIVA)
    assert len(meiva_calls.read_text(encoding="utf-8").splitlines()) == 1

    with pytest.raises(ValueError, match=r"does not offer model 'gemini-3\.1-pro'"):
        _ = await catalogue.check_model(Harness.MEIVA, "gemini-3.1-pro", None)
    assert not agy_calls.exists()

    now += timedelta(seconds=1)
    _ = await catalogue.inspect(Harness.MEIVA)
    assert len(meiva_calls.read_text(encoding="utf-8").splitlines()) == 2


async def test_unread_catalogue_is_not_cached_while_signed_out_is_cached(
    tmp_path: Path,
) -> None:
    calls = tmp_path / "agy-calls"
    mode = tmp_path / "agy-mode"
    _ = mode.write_text("unread", encoding="utf-8")
    agy_bin = tmp_path / "agy"
    _ = agy_bin.write_text(
        f"""#!/bin/sh
echo x >> '{calls}'
mode=$(cat '{mode}')
if [ "$mode" = "unread" ]; then
  exit 1
fi
if [ "$mode" = "signed_out" ]; then
  echo "authentication required" >&2
  exit 1
fi
echo 'gemini-3.1-pro-high  Gemini fixture'
""",
        encoding="utf-8",
    )
    agy_bin.chmod(0o755)
    now = datetime(2026, 12, 26, tzinfo=UTC)
    catalogue = HarnessRestartCatalogue(
        HostConfig(node="mini", cluster="fixture", port=1, antigravity=agy_bin),
        tmp_path,
        host_home=tmp_path,
        meiva_home=tmp_path,
        environ={},
        meiva_harness_environ={"PATH": "/usr/bin:/bin"},
        clock=lambda: now,
        uid=os.geteuid(),
    )

    # Transient unread failure is not cached: next call re-probes immediately without clock advance.
    with pytest.raises(CatalogueUnreadError):
        _ = await catalogue.check_model(Harness.ANTIGRAVITY, "gemini-3.1-pro", None)
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1

    _ = mode.write_text("ok", encoding="utf-8")
    assert await catalogue.check_model(Harness.ANTIGRAVITY, "gemini-3.1-pro", None) == (
        "gemini-3.1-pro",
        None,
    )
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 2

    # Deterministic signed-out refusal stays cached for the full 15-minute TTL.
    now += timedelta(minutes=15)
    _ = mode.write_text("signed_out", encoding="utf-8")
    first = await catalogue.inspect(Harness.ANTIGRAVITY)
    assert first.launchable is False
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 3

    _ = mode.write_text("ok", encoding="utf-8")
    now += timedelta(minutes=14, seconds=59)
    second = await catalogue.inspect(Harness.ANTIGRAVITY)
    assert second == first
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 3

    now += timedelta(seconds=1)
    recovered = await catalogue.inspect(Harness.ANTIGRAVITY)
    assert recovered.launchable is True
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 4


def test_host_sdk_refusal_classifies_catalogue_unread_as_unavailable() -> None:
    unread = sdk_refusal(CatalogueUnreadError("agy models did not answer in time (18s)"))
    assert unread is not None
    assert unread.reason == "unavailable"

    invalid = sdk_refusal(ValueError("does not offer model 'missing'"))
    assert invalid is not None
    assert invalid.reason == "invalid_request"


async def test_create_agent_returns_503_on_catalogue_unread() -> None:
    class _FailingBirth:
        def __init__(self, error: Exception) -> None:
            self._error = error

        async def create_user_agent(
            self,
            *,
            harness: Harness,
            model: str,
            reasoning_effort: str | None,
            label: str | None,
        ) -> tuple[object, int | None]:
            del harness, model, reasoning_effort, label
            raise self._error

    submission = CreateAgentSubmission(
        machine="mini",
        harness=Harness.ANTIGRAVITY,
        model="gemini-3.1-pro",
    )
    svc_unread = HostCreateAgentService(
        node="mini",
        known_hosts=frozenset({"mini"}),
        catalogue=_FakeCatalogue(),  # type: ignore[arg-type]
        birth_service=_FailingBirth(CatalogueUnreadError("antigravity could not be probed")),  # type: ignore[arg-type]
        pull_peers=_make_service([]).pull_peers,
        create_remote=None,
    )
    status, body, _ = await svc_unread.create(submission)
    assert status == 503
    assert "could not be probed" in json.loads(body)["error"]

    svc_invalid = HostCreateAgentService(
        node="mini",
        known_hosts=frozenset({"mini"}),
        catalogue=_FakeCatalogue(),  # type: ignore[arg-type]
        birth_service=_FailingBirth(ValueError("unknown model")),  # type: ignore[arg-type]
        pull_peers=_make_service([]).pull_peers,
        create_remote=None,
    )
    status_bad, body_bad, _ = await svc_invalid.create(submission)
    assert status_bad == 400
    assert "unknown model" in json.loads(body_bad)["error"]
