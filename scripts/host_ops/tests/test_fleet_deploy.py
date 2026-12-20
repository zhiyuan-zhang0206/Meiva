from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from meiva_meta_harness.deploy_tools import cli
from meiva_meta_harness.deploy_tools.deploy_report import render_fleet_timings
from meiva_meta_harness.deploy_tools.fleet import (
    FleetConfig,
    FleetHostTarget,
    FleetRolloutResult,
    deploy_fleet,
    load_fleet_config,
)
from meiva_meta_harness.host_deploy import (
    DeployActionRequest,
    DeployPrepareReply,
    DeployStatusReply,
    PeerControllerConfig,
)
from meiva_meta_harness.host_deploy.git_store import BundleInfo, StagedBundles

_SAMPLE_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def _sample_host_dict() -> dict[str, object]:
    return {"health_timeout_s": 15.0, "web_health_timeout_s": 20.0}


def test_load_fleet_config_validates_strictly(tmp_path: Path) -> None:
    cfg_path = tmp_path / "fleet.json"
    _ = cfg_path.write_text(
        json.dumps(
            {
                "controller_home": "/srv/meiva/host",
                "hosts": {
                    "local": {},
                    "main-mini": _sample_host_dict(),
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_fleet_config(cfg_path)
    assert list(cfg.hosts) == ["local", "main-mini"]
    assert cfg.controller_home == "/srv/meiva/host"
    assert cfg.hosts["local"].health_timeout_s == 30.0
    assert cfg.hosts["main-mini"].health_timeout_s == 15.0
    assert cfg.hosts["main-mini"].web_health_timeout_s == 20.0

    bad_payloads: list[tuple[object, type[Exception], str]] = [
        ([], ValueError, "JSON object"),
        ({"hosts": {}, "extra": 1}, ValueError, "Unknown top-level"),
        ({"hosts": {}}, ValueError, "non-empty JSON object"),
        ({"hosts": {"bad host": _sample_host_dict()}}, ValueError, "whitespace"),
        ({"hosts": {"a": {**_sample_host_dict(), "unknown": 1}}}, ValueError, "Unknown keys"),
        (
            {"hosts": {"a": {**_sample_host_dict(), "name": "other"}}},
            ValueError,
            "must match host key",
        ),
        (
            {"hosts": {"a": {**_sample_host_dict(), "health_timeout_s": 0}}},
            ValueError,
            "finite and > 0",
        ),
        ({"hosts": {"a": {"force": "yes"}}}, TypeError, "boolean"),
        ({"hosts": {"a": {"peer_url": "   "}}}, ValueError, "non-empty"),
        ({"hosts": {"a": {"ssh_target": "mini"}}}, ValueError, "Unknown keys"),
        ({"hosts": {"a": {}}, "services": {}}, ValueError, "Unknown top-level"),
    ]
    for payload, exc_type, match in bad_payloads:
        _ = cfg_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(exc_type, match=match):
            _ = load_fleet_config(cfg_path)


def _target(name: str) -> FleetHostTarget:
    return FleetHostTarget(name=name, peer_url=f"http://127.0.0.1:1/{name}")


def _config(*names: str) -> FleetConfig:
    return FleetConfig(hosts={n: _target(n) for n in names})


def _controller(home: Path) -> PeerControllerConfig:
    return PeerControllerConfig(node="air", host_home=home, endpoints={})


def _git_runner(argv: Sequence[str], _stdin: bytes | None = None, /) -> tuple[int, str, str]:
    return 0, _SAMPLE_SHA + "\n", ""


def _status_reply(doc: dict[str, object]) -> DeployStatusReply:
    return DeployStatusReply.model_validate(
        {
            "release_id": _RELEASE,
            "status": "active",
            "current_target": None,
            "previous_target": None,
            "message": "ok",
            "updated_at": "2026-12-20T00:00:00Z",
            **doc,
        }
    )


def _bundles(base: str | None) -> StagedBundles:
    full = BundleInfo(Path("/x/full.bundle"), "a" * 64, 1000)
    delta = None if base is None else BundleInfo(Path("/x/delta.bundle"), "b" * 64, 100)
    return StagedBundles(full=full, delta=delta)


class _Calls:
    def __init__(self) -> None:
        self.prepared: list[str] = []
        self.activated: list[str] = []
        self.status_reads: list[str] = []
        self.sent_actions: set[str] = set()
        self.bases: list[str | None] = []
        self.lock = threading.Lock()


_RELEASE = f"rel-{_SAMPLE_SHA[:10]}"


def _run_fleet(
    tmp_path: Path,
    names: tuple[str, ...],
    *,
    fail_prepare: str | None = None,
    activate_doc: dict[str, object] | None = None,
    activate_docs: dict[str, dict[str, object]] | None = None,
    activate_error: str | None = None,
    status_docs: dict[str, dict[str, object]] | None = None,
    unreachable: str | None = None,
    delay_s: float = 0.0,
    current_release: str | None = None,
) -> tuple[FleetRolloutResult, _Calls]:
    home = tmp_path / "ctrl"
    (home / "releases").mkdir(parents=True)
    if current_release is not None:
        (home / "releases" / current_release).mkdir()
        (home / "current").symlink_to(home / "releases" / current_release)
    calls = _Calls()

    def stager(
        _c: PeerControllerConfig, _r: Path, _rid: str, _sha: str, base: str | None
    ) -> StagedBundles:
        calls.bases.append(base)
        return _bundles(base)

    def prepare(**kw: object) -> DeployPrepareReply:
        node = str(kw["target_node"])
        time.sleep(delay_s)
        if node == fail_prepare:
            raise RuntimeError("uv sync failed")
        with calls.lock:
            calls.prepared.append(node)
        return DeployPrepareReply(
            release_id=_RELEASE,
            status="staged",
            commit_sha=_SAMPLE_SHA,
            message="prepared",
            bundle_kind="delta",
            cache_hits=("venv", "node_modules"),
        )

    active: dict[str, object] = {
        "status": "active",
        "ok": True,
        "current_target": f"/srv/meiva/host/releases/{_RELEASE}",
        "previous_target": "/srv/meiva/host/releases/rel-previous",
        "restarted_services": ["host", "web"],
    }

    def activate(**kw: object) -> DeployStatusReply:
        node = str(kw["target_node"])
        time.sleep(delay_s)
        with calls.lock:
            calls.activated.append(node)
        if node == unreachable:
            raise TimeoutError("host never answered")
        if node == activate_error:
            raise RuntimeError("HTTP 409: deployment rel already in progress")
        return _status_reply((activate_docs or {}).get(node) or {**active, **(activate_doc or {})})

    def transact(request: httpx.Request) -> httpx.Response:
        action = DeployActionRequest.model_validate_json(request.content)
        with calls.lock:
            calls.sent_actions.add(action.action)
            calls.status_reads.append(action.target_node)
        if status_docs is not None and (doc := status_docs.get(action.target_node)) is not None:
            return httpx.Response(
                200, json=_status_reply(doc).model_dump(mode="json"), request=request
            )
        raise httpx.ConnectError("host is unreachable", request=request)

    with httpx.Client(transport=httpx.MockTransport(transact)) as client:
        result = deploy_fleet(
            _config(*names),
            repo_path=tmp_path,
            controller=_controller(home),
            runner=_git_runner,
            stage_bundles=stager,
            prepare_fn=prepare,
            activate_fn=activate,
            peer_client=client,
            sleep=lambda _s: None,
        )
    return result, calls


def test_deploy_fleet_dry_run_plans_every_host(tmp_path: Path) -> None:
    result = deploy_fleet(_config("a", "b"), repo_path=tmp_path, dry_run=True, runner=_git_runner)
    assert result.dry_run and result.ok and [h.name for h in result.hosts] == ["a", "b"]
    with pytest.raises(ValueError, match="Unknown target"):
        _ = deploy_fleet(
            _config("a"), repo_path=tmp_path, target_names=["zzz"], dry_run=True, runner=_git_runner
        )


def test_prepare_failure_on_one_host_activates_no_host(tmp_path: Path) -> None:
    result, calls = _run_fleet(tmp_path, ("a", "b", "c"), fail_prepare="b")
    assert not result.ok
    assert calls.activated == []
    by_name = {h.name: h for h in result.hosts}
    assert "prepare failed: uv sync failed" in by_name["b"].message
    assert "another host failed prepare" in by_name["a"].message
    assert result.controller_timings["activate_wall_s"] == 0.0


def test_two_phase_rollout_reports_wall_clock_not_sum_of_hosts(tmp_path: Path) -> None:
    result, calls = _run_fleet(tmp_path, ("a", "b", "c"), delay_s=0.15)
    assert result.ok and sorted(calls.activated) == ["a", "b", "c"]
    t = result.controller_timings
    assert t["prepare_wall_s"] < 0.4  # three concurrent 0.15s hosts, not their 0.45s sum
    assert t["activate_wall_s"] < 0.4
    assert t["fleet_wall_s"] >= t["prepare_wall_s"] + t["activate_wall_s"]
    assert t["full_bytes"] == 1000.0 and t["delta_bytes"] == 0.0


def test_base_release_is_detected_from_controller_current(tmp_path: Path) -> None:
    result, calls = _run_fleet(tmp_path, ("a",), current_release="rel-base")
    assert calls.bases == ["rel-base"] and result.controller_timings["delta_bytes"] == 100.0
    _result, none_calls = _run_fleet(tmp_path / "other", ("a",))
    assert none_calls.bases == [None]


def test_web_only_change_reports_zero_host_downtime(tmp_path: Path) -> None:
    doc: dict[str, object] = {
        "restarted_services": ["web"],
        "skipped_services": ["host", "browser"],
        "host_downtime_external_s": 0.0,
        "host_downtime_internal_s": 0.0,
    }
    result, _calls = _run_fleet(tmp_path, ("a",), activate_doc=doc)
    host = result.hosts[0]
    assert host.restarted_services == ("web",) and host.skipped_services == ("host", "browser")
    assert host.host_downtime_external_s == 0.0 and host.host_downtime_internal_s == 0.0
    assert host.bundle_kind == "delta" and host.cache_hits == ("venv", "node_modules")
    text = render_fleet_timings(result)
    assert "restarted=web" in text and "external=0s internal=0s" in text


def test_fleet_cli_rejects_retired_flags(tmp_path: Path) -> None:
    for flag in ("--web-only", "--backend-only", "--transport=ssh"):
        with pytest.raises(SystemExit):
            _ = cli.main(["fleet", flag, "--dry-run"])


def test_every_host_updates_without_any_decision_phase(tmp_path: Path) -> None:
    names = ("a", "b", "c", "d")
    result, calls = _run_fleet(tmp_path, names)
    assert result.ok and sorted(calls.activated) == list(names)
    assert calls.sent_actions == set()  # no status read or control command after a clean update
    for host in result.hosts:
        assert host.outcome == "ok" and set(host.phase_s) == {"prepare", "activate"}
    assert "Host a (ok, prepare=" in render_fleet_timings(result)


def test_a_failed_host_stays_where_it_stopped_and_the_fleet_reports_every_state(
    tmp_path: Path,
) -> None:
    failed: dict[str, object] = {
        "status": "failed",
        "ok": False,
        "message": "web did not serve /login",
        "current_target": f"/srv/meiva/host/releases/{_RELEASE}",
        "previous_target": "/srv/meiva/host/releases/rel-previous",
        "restarted_services": ["host", "web"],
        "failed_service": "web",
        "quiesced": True,
    }
    result, calls = _run_fleet(tmp_path, ("a", "b", "c"), activate_docs={"b": failed})
    assert not result.ok and sorted(calls.activated) == ["a", "b", "c"]
    assert calls.sent_actions == set()  # nothing is sent to undo the update
    assert [h.outcome for h in result.hosts] == ["ok", "failed", "ok"]
    host = result.hosts[1]
    assert host.failed_service == "web" and host.restarted_services == ("host", "web")
    assert host.quiesced is True
    assert host.current_target and host.current_target.endswith(_RELEASE)
    assert host.previous_target == "/srv/meiva/host/releases/rel-previous"
    assert "FLEET UPDATE INCOMPLETE" in result.message and "FAILED on b" in result.message
    assert "No rollback is performed" in result.message
    rendered = render_fleet_timings(result)
    assert (
        "failed_service=web" in rendered
        and "previous=/srv/meiva/host/releases/rel-previous" in rendered
        and "quiesced=true" in rendered
    )


def test_fleet_message_includes_controller_error_with_status_message(tmp_path: Path) -> None:
    staged: dict[str, object] = {
        "status": "staged",
        "message": f"Staged release {_RELEASE}",
        "current_target": "/srv/meiva/host/releases/rel-previous",
    }
    result, _calls = _run_fleet(tmp_path, ("a",), activate_error="a", status_docs={"a": staged})
    assert not result.ok
    host = result.hosts[0]
    assert host.outcome == "unconfirmed"
    assert f"Staged release {_RELEASE}" in host.message
    assert "HTTP 409" in host.message and "already in progress" in host.message


def test_an_unreachable_host_is_reported_unconfirmed_not_restored(tmp_path: Path) -> None:
    result, calls = _run_fleet(tmp_path, ("a", "b"), unreachable="a")
    assert not result.ok and calls.sent_actions == {"status"}
    assert result.hosts[0].outcome == "unreachable or unconfirmed"
    assert "host is unreachable" in result.hosts[0].message
    assert result.hosts[1].outcome == "ok"
    assert "state not confirmed: a" in result.message
