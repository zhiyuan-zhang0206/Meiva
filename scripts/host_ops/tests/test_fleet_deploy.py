from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from scripts.host_ops.host_deploy import (
    FleetConfig,
    FleetHostTarget,
    FleetRolloutResult,
    cli,
    deploy_fleet,
    load_fleet_config,
)
from scripts.host_ops.host_deploy.deploy_report import render_fleet_timings
from services.agent_runner.host_deploy import PeerControllerConfig
from services.agent_runner.host_deploy.git_store import BundleInfo, StagedBundles

_SAMPLE_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def _sample_host_dict(
    *,
    ssh_target: str | None = "main-mini",
    web_label: str | None = "io.meiva.web.main-mini",
) -> dict[str, object]:
    return {
        "ssh_target": ssh_target,
        "host_home": "/Users/test/.meiva/host",
        "python_bin": "/opt/homebrew/bin/python3.12",
        "uv_bin": "/opt/homebrew/bin/uv",
        "node_bin": "/opt/homebrew/bin/node",
        "pnpm_bin": "/opt/homebrew/bin/pnpm",
        "host_label": "io.meiva.host.main-mini",
        "web_label": web_label,
        "browser_port": 8280,
        "web_port": 8290,
        "health_timeout_s": 15.0,
        "web_health_timeout_s": 20.0,
        "backup_host_db": True,
    }


def test_load_fleet_config_validates_strictly(tmp_path: Path) -> None:
    cfg_path = tmp_path / "fleet.json"
    _ = cfg_path.write_text(
        json.dumps(
            {
                "hosts": {
                    "local": _sample_host_dict(ssh_target=None, web_label=None),
                    "main-mini": _sample_host_dict(ssh_target="main-mini"),
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = load_fleet_config(cfg_path)
    assert list(cfg.hosts) == ["local", "main-mini"]
    assert cfg.hosts["local"].ssh_target is None
    assert cfg.hosts["local"].web_label is None
    assert cfg.hosts["main-mini"].browser_port == 8280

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
        ({"hosts": {"a": {**_sample_host_dict(), "browser_port": 70000}}}, ValueError, "1..65535"),
        ({"hosts": {"a": {**_sample_host_dict(), "web_port": True}}}, TypeError, "integer port"),
        (
            {"hosts": {"a": {**_sample_host_dict(), "health_timeout_s": 0}}},
            ValueError,
            "finite and > 0",
        ),
        ({"hosts": {"a": {**_sample_host_dict(), "backup_host_db": "yes"}}}, TypeError, "boolean"),
        ({"hosts": {"a": {**_sample_host_dict(), "host_home": "   "}}}, ValueError, "non-empty"),
        (
            {"hosts": {"a": {**_sample_host_dict(), "ssh_target": "mini; rm -rf /"}}},
            ValueError,
            "unsafe characters",
        ),
    ]
    for payload, exc_type, match in bad_payloads:
        _ = cfg_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(exc_type, match=match):
            _ = load_fleet_config(cfg_path)


def _target(name: str, *, web_label: str | None = "io.meiva.web.x") -> FleetHostTarget:
    return FleetHostTarget(
        name=name,
        ssh_target=None,
        host_home=f"/Users/test/{name}/host",
        python_bin="/usr/bin/python3",
        uv_bin="/opt/homebrew/bin/uv",
        node_bin="/opt/homebrew/bin/node",
        pnpm_bin="/opt/homebrew/bin/pnpm",
        host_label=f"io.meiva.host.{name}",
        web_label=web_label,
        peer_url=f"http://127.0.0.1:1/{name}",
    )


def _config(*names: str) -> FleetConfig:
    return FleetConfig(hosts={n: _target(n) for n in names})


def _controller(home: Path) -> PeerControllerConfig:
    return PeerControllerConfig(
        node="air", cluster="c", host_home=home, sign=lambda _b: bytes(64), endpoints={}
    )


def _git_runner(argv: Sequence[str], _stdin: bytes | None = None, /) -> tuple[int, str, str]:
    return 0, _SAMPLE_SHA + "\n", ""


def _bundles(base: str | None) -> StagedBundles:
    full = BundleInfo(Path("/x/full.bundle"), "a" * 64, 1000)
    delta = None if base is None else BundleInfo(Path("/x/delta.bundle"), "b" * 64, 100)
    return StagedBundles(full=full, delta=delta)


class _Calls:
    def __init__(self) -> None:
        self.prepared: list[str] = []
        self.activated: list[str] = []
        self.decided: dict[str, str] = {}
        self.commit_timeouts: set[object] = set()
        self.bases: list[str | None] = []
        self.lock = threading.Lock()


def _run_fleet(
    tmp_path: Path,
    names: tuple[str, ...],
    *,
    fail_prepare: str | None = None,
    activate_doc: dict[str, object] | None = None,
    activate_docs: dict[str, dict[str, object]] | None = None,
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

    def prepare(**kw: object) -> dict[str, object]:
        node = str(kw["target_node"])
        time.sleep(delay_s)
        if node == fail_prepare:
            raise RuntimeError("uv sync failed")
        with calls.lock:
            calls.prepared.append(node)
        return {"bundle_kind": "delta", "cache_hits": ["venv", "node_modules"]}

    awaiting: dict[str, object] = {"status": "activating", "phase": "awaiting_commit"}
    activated: dict[str, dict[str, object]] = {}

    def activate(**kw: object) -> dict[str, object]:
        node = str(kw["target_node"])
        time.sleep(delay_s)
        doc = (activate_docs or {}).get(node) or {**awaiting, **(activate_doc or {})}
        with calls.lock:
            calls.activated.append(node)
            calls.commit_timeouts.add(kw["commit_timeout_s"])
            activated[node] = doc
        return doc

    def decide(**kw: object) -> dict[str, object]:
        node, decision = str(kw["target_host"]), str(kw["decision"])
        with calls.lock:
            calls.decided[node] = decision
        final = (
            {"status": "active", "ok": True} if decision == "commit" else {"status": "rolled_back"}
        )
        return {**activated[node], **final, "phase": None}

    result = deploy_fleet(
        _config(*names),
        repo_path=tmp_path,
        controller=_controller(home),
        runner=_git_runner,
        stage_bundles=stager,
        prepare_fn=prepare,
        activate_fn=activate,
        decide_fn=decide,
        peer_client=httpx.Client(),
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


def test_every_host_is_committed_only_when_every_host_is_healthy(tmp_path: Path) -> None:
    result, calls = _run_fleet(tmp_path, ("a", "b", "c"))
    assert result.ok and calls.decided == {"a": "commit", "b": "commit", "c": "commit"}
    # Each host waits for the decision long enough for the slowest host's whole activation.
    assert calls.commit_timeouts == {120.0 + 30.0 + 30.0 + 120.0}
    for host in result.hosts:
        assert host.outcome == "ok" and set(host.phase_s) == {"prepare", "activate", "commit"}
    assert "Host a (ok, prepare=" in render_fleet_timings(result)


def test_one_unhealthy_host_rolls_every_host_back(tmp_path: Path) -> None:
    failed: dict[str, object] = {"status": "rolled_back", "message": "host health probe failed"}
    result, calls = _run_fleet(tmp_path, ("a", "b", "c"), activate_docs={"b": failed})
    assert not result.ok
    # b already flipped back on its own; the hosts holding the release are told to roll back.
    assert calls.decided == {"a": "rollback", "c": "rollback"}
    assert [h.outcome for h in result.hosts] == ["rolled back", "rolled back", "rolled back"]
    assert set(result.hosts[0].phase_s) == {"prepare", "activate", "rollback"}
    assert set(result.hosts[1].phase_s) == {"prepare", "activate"}
