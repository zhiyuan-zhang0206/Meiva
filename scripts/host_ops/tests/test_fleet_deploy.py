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
from services.agent_runner.host_deploy import (
    DeployActionRequest,
    PeerControllerConfig,
    SignedDeployAction,
)
from services.agent_runner.host_deploy.git_store import BundleInfo, StagedBundles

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
        self.pruned: list[str] = []
        self.rollback_attempts: list[str] = []
        self.live: dict[str, dict[str, object]] = {}
        self.status_reads: list[tuple[str, str]] = []
        self.commit_timeouts: set[object] = set()
        self.bases: list[str | None] = []
        self.lock = threading.Lock()

    def restore(self, node: str) -> None:
        doc = self.live[node]
        self.live[node] = {
            **doc,
            "status": "rolled_back",
            "phase": None,
            "ok": False,
            "current_target": doc.get("previous_target"),
        }

    def recover(self, node: str, failing: str | None) -> httpx.Response:
        assert self.live[node]["status"] == "active"
        self.rollback_attempts.append(node)
        if node == failing:
            return httpx.Response(500, json={"message": "rollback bootstrap failed"})
        committed = self.live[node]["current_target"]
        self.restore(node)
        self.live[node]["previous_target"] = committed
        return httpx.Response(200, json={"status": "scheduled"})

    def read_status(
        self,
        action: DeployActionRequest,
        request: httpx.Request,
        *,
        unreachable: str | None,
        failed_recovery: str | None,
    ) -> httpx.Response:
        node = action.target_node
        self.status_reads.append((node, action.release_id))
        if node == unreachable and node in self.decided:
            raise httpx.ConnectError("host is unreachable", request=request)
        if action.release_id.endswith(".rollback") and node == failed_recovery:
            return httpx.Response(404)
        return httpx.Response(200, json=self.live[node])


def _run_fleet(
    tmp_path: Path,
    names: tuple[str, ...],
    *,
    fail_prepare: str | None = None,
    activate_doc: dict[str, object] | None = None,
    activate_docs: dict[str, dict[str, object]] | None = None,
    unhealthy_waiter: str | None = None,
    lost_commit: str | None = None,
    lost_commit_reply: str | None = None,
    failed_recovery: str | None = None,
    unreachable_after_commit: str | None = None,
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

    awaiting: dict[str, object] = {
        "status": "activating",
        "phase": "awaiting_commit",
        "healthy": True,
        "current_target": f"/srv/meiva/host/releases/rel-{_SAMPLE_SHA[:10]}",
        "previous_target": "/srv/meiva/host/releases/rel-previous",
        "restarted_services": ["host", "web"],
    }
    live = calls.live

    def activate(**kw: object) -> dict[str, object]:
        node = str(kw["target_node"])
        time.sleep(delay_s)
        doc = (activate_docs or {}).get(node) or {**awaiting, **(activate_doc or {})}
        with calls.lock:
            calls.activated.append(node)
            calls.commit_timeouts.add(kw["commit_timeout_s"])
            live[node] = {**doc, "healthy": False} if node == unhealthy_waiter else doc
        return doc

    def transact(request: httpx.Request) -> httpx.Response:
        action = SignedDeployAction.model_validate_json(request.content).request
        node = action.target_node
        with calls.lock:
            if action.action == "status":
                return calls.read_status(
                    action,
                    request,
                    unreachable=unreachable_after_commit,
                    failed_recovery=failed_recovery,
                )
            if action.action == "prune":
                assert all(doc["status"] == "active" for doc in live.values())
                assert len(calls.status_reads) >= 2 * len(names)
                calls.pruned.append(node)
                return httpx.Response(200, json={"status": "pruned"})
            if action.action == "rollback_committed":
                return calls.recover(node, failed_recovery)
            calls.decided[node] = action.action
            if action.action == "commit" and node == lost_commit:
                calls.restore(node)
                live[node]["message"] = "decision timeout"
                raise httpx.ConnectError("commit could not reach the host", request=request)
            final = (
                {"status": "active", "ok": True}
                if action.action == "commit"
                else {"status": "rolled_back"}
            )
            live[node] = {**live[node], **final, "phase": None}
            if action.action == "commit" and node == lost_commit_reply:
                raise httpx.ReadTimeout("commit reply was lost", request=request)
            return httpx.Response(200, json={"accepted": True})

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
            monotonic=(lambda: time.monotonic() * 100_000) if unreachable_after_commit else None,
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


def test_every_host_is_committed_only_when_every_host_is_healthy(tmp_path: Path) -> None:
    names = ("a", "b", "c", "d")
    result, calls = _run_fleet(tmp_path, names)
    assert result.ok and calls.decided == dict.fromkeys(names, "commit")
    assert sorted(calls.pruned) == list(names) and calls.rollback_attempts == []
    # Each host waits for the decision long enough for the slowest host's whole activation.
    assert calls.commit_timeouts == {120.0 + 30.0 + 30.0 + 120.0}
    for host in result.hosts:
        assert host.outcome == "ok" and set(host.phase_s) == {
            "prepare",
            "activate",
            "readiness",
            "commit",
        }
    assert "Host a (ok, prepare=" in render_fleet_timings(result)


def test_one_unhealthy_host_rolls_every_host_back(tmp_path: Path) -> None:
    failed: dict[str, object] = {"status": "rolled_back", "message": "host health probe failed"}
    result, calls = _run_fleet(tmp_path, ("a", "b", "c"), activate_docs={"b": failed})
    assert not result.ok
    assert calls.decided == {"a": "rollback", "b": "rollback", "c": "rollback"}
    assert [h.outcome for h in result.hosts] == ["rolled back"] * 3
    assert not result.fleet_split and calls.pruned == []
    assert set(result.hosts[0].phase_s) == {"prepare", "activate", "readiness", "rollback"}


def test_early_host_losing_health_is_freshly_checked_and_all_hosts_roll_back(
    tmp_path: Path,
) -> None:
    result, calls = _run_fleet(tmp_path, ("a", "b", "c"), unhealthy_waiter="a")
    assert not result.ok and not result.fleet_split
    assert calls.decided == {"a": "rollback", "b": "rollback", "c": "rollback"}
    assert [h.outcome for h in result.hosts] == ["rolled back"] * 3
    assert calls.pruned == []


def test_missed_commit_rolls_back_the_whole_fleet_without_pruning(tmp_path: Path) -> None:
    names = ("a", "b", "c", "d")
    result, calls = _run_fleet(tmp_path, names, lost_commit="a")
    assert not result.ok and result.rolled_back_after_split and not result.fleet_split
    assert calls.pruned == [] and sorted(calls.rollback_attempts) == ["b", "c", "d"]
    assert all(
        doc["current_target"] == "/srv/meiva/host/releases/rel-previous"
        for doc in calls.live.values()
    )
    assert sorted(calls.status_reads[-4:]) == [
        ("a", f"rel-{_SAMPLE_SHA[:10]}"),
        *((name, f"rel-{_SAMPLE_SHA[:10]}.rollback") for name in names[1:]),
    ]
    assert [host.outcome for host in result.hosts] == ["rolled back"] * 4
    assert all(not host.recovery_commands for host in result.hosts)
    rendered = render_fleet_timings(result)
    assert "FLEET ROLLED BACK AFTER SPLIT" in rendered
    assert all(f"Host {name} (rolled back" in rendered for name in names)


def test_failed_fleet_rollback_reports_split_and_recovery_without_pruning(tmp_path: Path) -> None:
    result, calls = _run_fleet(tmp_path, ("a", "b", "c", "d"), lost_commit="a", failed_recovery="b")
    assert not result.ok and result.fleet_split and calls.pruned == []
    assert not result.rolled_back_after_split and sorted(calls.rollback_attempts) == ["b", "c", "d"]
    assert {h.name: h.outcome for h in result.hosts} == {
        "a": "rolled back",
        "b": "active on target",
        "c": "rolled back",
        "d": "rolled back",
    }
    assert result.hosts[0].recovery_commands == ()
    status, rollback = result.hosts[1].recovery_commands
    assert status.endswith("status --home /srv/meiva/host")
    assert rollback.endswith("host rollback --home /srv/meiva/host")
    rendered = render_fleet_timings(result)
    assert "FLEET SPLIT" in rendered and "Host a (rolled back" in rendered
    assert (
        "Host b (active on target" in rendered
        and rollback in rendered
        and "rollback bootstrap failed" in rendered
    )


def test_lost_commit_reply_uses_the_hosts_final_state(tmp_path: Path) -> None:
    result, calls = _run_fleet(tmp_path, ("a", "b", "c", "d"), lost_commit_reply="a")
    assert result.ok and not result.fleet_split
    assert sorted(calls.pruned) == ["a", "b", "c", "d"] and calls.rollback_attempts == []


def test_unreachable_final_status_withholds_cleanup_and_shows_recovery(tmp_path: Path) -> None:
    result, calls = _run_fleet(tmp_path, ("a", "b"), unreachable_after_commit="a")
    assert not result.ok and result.fleet_split and calls.pruned == []
    assert calls.rollback_attempts == []
    assert result.hosts[0].outcome == "unreachable or unconfirmed"
    assert "host is unreachable" in result.hosts[0].message
    assert result.hosts[0].recovery_commands[0].endswith("status --home /srv/meiva/host")
    assert result.hosts[1].outcome == "active on target"
