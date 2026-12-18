from __future__ import annotations

import json
import logging
import plistlib
import re
import threading
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import NodeKey
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from services.agent_runner.host_deploy import deploy_prune, deploy_timings
from services.agent_runner.host_deploy.config import LocalDeployConfig
from services.agent_runner.host_deploy.contracts import (
    ActivateSpec,
    DeployResult,
    HostLayout,
    SubprocessRunner,
    deploy_decision_path,
    rollback_run_id,
)
from services.agent_runner.host_deploy.deploy_inputs import (
    backend_lock_digest,
    read_input_marker,
    tree_digest,
    write_input_marker,
)
from services.agent_runner.host_deploy.deploy_timings import (
    StageRecorder,
    configure_deploy_logging,
    merge_into_status,
    summarize_timings,
)
from services.agent_runner.host_deploy.fs_ops import (
    atomic_symlink,
    read_deploy_status,
    write_deploy_status,
)
from services.agent_runner.host_deploy.launchd import (
    graceful_restart_launchd_service,
    reap_stale_deploy_plists,
)
from services.agent_runner.host_deploy.peer_routes import PeerDeployService
from services.agent_runner.host_deploy.plist import deploy_plist_label
from services.agent_runner.host_deploy.updater import load_activate_spec, run_transient_update
from services.agent_runner.host_deploy.wire import DeployActionRequest, sign_deploy_action

# A legacy host.json roster: the deployer reads the active Agents from it before the import.
_NODE_JSON = '{"node":"mini","agents":[{"agent":"0190a000-0000-7000-8000-000000000001"}]}'

_OBJ = TypeAdapter(dict[str, object])
_NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
_COMMIT = "c1d2e3f4a5b60718293a4b5c6d7e8f9012345678"


class _Ticker:
    """Deterministic monotonic source: every read advances one second."""

    def __init__(self) -> None:
        self.value = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            self.value += 1.0
            return self.value


def _recorder(
    tmp_path: Path, *, leg: str = "prepare", echo: list[str] | None = None
) -> StageRecorder:
    return StageRecorder(
        release_id="rel-x",
        leg=leg,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        status_path=tmp_path / "state" / "deploy-runs" / "rel-x.json",
        echo=None if echo is None else echo.append,
    )


def _stages_of(doc: dict[str, object]) -> list[dict[str, object]]:
    return TypeAdapter(list[dict[str, object]]).validate_python(doc["stages"])


def test_stage_recorder_records_events_status_and_failures(tmp_path: Path) -> None:
    echoed: list[str] = []
    rec = _recorder(tmp_path, echo=echoed)
    with rec.stage("extract", component="web") as meta:
        meta["files"] = 3
    with rec.stage("web_validate") as meta:
        meta["status"] = "skipped"
    with pytest.raises(RuntimeError, match="boom"), rec.stage("uv_sync"):
        raise RuntimeError("boom")
    rec.add("bundle_fetch", duration_s=2.5, component="backend")

    stages = rec.stages()
    assert [s["name"] for s in stages] == ["extract", "web_validate", "uv_sync", "bundle_fetch"]
    first = stages[0]
    assert first["status"] == "ok" and first["duration_s"] == 1.0
    assert first["meta"] == {"component": "web", "files": 3}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", str(first["started_at"]))
    assert str(first["ended_at"]).endswith("Z")
    assert stages[1]["status"] == "skipped"
    assert stages[2]["status"] == "failed"
    assert stages[2]["meta"] == {"error": "boom"}
    assert stages[3]["duration_s"] == 2.5

    assert len(echoed) == 7  # three starts plus four ends


def test_stage_recorder_flushes_status_and_events(tmp_path: Path) -> None:
    status_path = tmp_path / "state" / "deploy-runs" / "rel-x.json"
    rec = _recorder(tmp_path)
    with rec.stage("extract"):
        pass
    rec.add("bundle_fetch", duration_s=2.5)
    rec.flush(extra={"web_unchanged": False})
    doc = read_deploy_status(status_path)
    assert doc is not None
    assert [s["name"] for s in _stages_of(doc)] == ["extract", "bundle_fetch"]
    assert TypeAdapter(dict[str, float]).validate_python(doc["timings"])["extract_s"] == 1.0

    events = [
        _OBJ.validate_json(line)
        for line in deploy_timings.events_path_for(status_path).read_text().splitlines()
    ]
    assert [e["event"] for e in events] == ["stage_start", "stage_end", "stage_end"]
    assert {e["release_id"] for e in events} == {"rel-x"}


def test_status_overwrite_keeps_timings_and_begin_run_resets(tmp_path: Path) -> None:
    status_path = tmp_path / "state" / "deploy-runs" / "rel-x.json"
    rec = _recorder(tmp_path)
    with rec.stage("extract"):
        pass
    rec.flush(extra={"web_unchanged": True, "cache_hits": ["web"]})
    result = DeployResult("rel-x", "active", None, None, None, "ok")
    write_deploy_status(status_path, result, now=_NOW, extra={"ok": True})
    doc = read_deploy_status(status_path)
    assert doc is not None
    assert doc["status"] == "active" and doc["web_unchanged"] is True
    assert [s["name"] for s in _stages_of(doc)] == ["extract"]
    assert doc["cache_hits"] == ["web"]

    # An explicit value in ``extra`` wins over the carried one.
    write_deploy_status(status_path, result, now=_NOW, extra={"web_unchanged": False})
    again = read_deploy_status(status_path)
    assert again is not None and again["web_unchanged"] is False

    fresh = _recorder(tmp_path)
    fresh.begin_run()
    reset = read_deploy_status(status_path)
    assert reset is not None
    assert "stages" not in reset and "web_unchanged" not in reset
    assert not deploy_timings.events_path_for(status_path).exists()


def test_merge_into_status_replaces_same_stage_and_sums_timings(tmp_path: Path) -> None:
    status_path = tmp_path / "rel-x.json"
    rec = _recorder(tmp_path)
    rec.add("bundle_fetch", duration_s=1.0, component="backend")
    rec.add("bundle_fetch", duration_s=2.0, component="web")
    merge_into_status(status_path, rec.stages())
    merge_into_status(status_path, rec.stages())
    doc = read_deploy_status(status_path)
    assert doc is not None
    assert len(_stages_of(doc)) == 2
    assert summarize_timings(rec.stages()) == {"bundle_fetch_s": 3.0}


def test_configure_deploy_logging_uses_utc_iso_timestamps(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        configure_deploy_logging()
        logging.getLogger("deploy.test").info("hello %s", "world")
        err = capsys.readouterr().err.strip().splitlines()[-1]
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ INFO deploy\.test: hello world", err), err


def test_input_digests_ignore_mtime_and_build_outputs(tmp_path: Path) -> None:
    root = tmp_path / "web"
    (root / "src").mkdir(parents=True)
    _ = (root / "src" / "a.ts").write_text("a")
    _ = (root / "package.json").write_text("{}")
    base = tree_digest(root)
    (root / "node_modules" / "x").mkdir(parents=True)
    _ = (root / "node_modules" / "x" / "i.js").write_text("junk")
    (root / ".next").mkdir()
    _ = (root / ".next" / "BUILD_ID").write_text("b")
    write_input_marker(root, {"web_build": "d"})
    assert tree_digest(root) == base
    assert read_input_marker(root) == {"web_build": "d"}
    _ = (root / "src" / "a.ts").write_text("changed")
    assert tree_digest(root) != base

    assert backend_lock_digest(root) is None
    _ = (root / "pyproject.toml").write_text("p")
    _ = (root / "uv.lock").write_text("l")
    first = backend_lock_digest(root)
    _ = (root / "uv.lock").write_text("l2")
    assert first is not None and backend_lock_digest(root) != first


# --- activate: post-active prune and full release cutover -----------------------------


def _seed_release(layout: HostLayout, rel: str, commit: str, *, pool: str | None = None) -> None:
    release = layout.releases_dir / rel
    release.mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        json.dumps({"commit": commit, "code_version": 1, "committed_at": "2026-12-16T00:00:00Z"}),
        encoding="utf-8",
    )
    if pool is not None:
        venv = layout.host_home / "shared" / "venvs" / pool
        venv.mkdir(parents=True, exist_ok=True)
        (release / ".venv").symlink_to(venv)


def _spec(tmp_path: Path, *, force: bool = True) -> ActivateSpec:
    home = tmp_path / "host"
    agents = tmp_path / "user" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist = agents / "deploy.plist"
    _ = plist.write_bytes(b"<plist/>")
    for label in (
        "io.meiva.host.mini",
        "io.meiva.web.mini",
        "io.meiva.host.mini.sidecar.browser",
        "io.meiva.host.mini.sidecar.browser-mcp",
    ):
        _ = (agents / f"{label}.plist").write_text("", encoding="utf-8")
    cfg = home / "node.json"
    _ = cfg.write_text(_NODE_JSON, encoding="utf-8")
    return ActivateSpec(
        release_id="rel-new",
        commit_sha="n" * 40,
        host_home=str(home),
        config_path=str(cfg),
        user_home=str(tmp_path / "user"),
        node_name="mini",
        launch_agents_dir=str(agents),
        uid=501,
        port=18281,
        browser_port=8280,
        web_port=8290,
        host_label="io.meiva.host.mini",
        web_label="io.meiva.web.mini",
        deploy_label=deploy_plist_label("mini", "rel-new"),
        plist_path=str(plist),
        keep_releases=1,
        force=force,
        health_timeout_s=0.5,
        web_health_timeout_s=0.5,
        darwin=False,
    )


def _activate_env(tmp_path: Path) -> HostLayout:
    layout = HostLayout(tmp_path / "host")
    _seed_release(layout, "rel-old", "o" * 40, pool="old-venv")
    _seed_release(layout, "rel-prev", "p" * 40, pool="live-venv")
    _seed_release(layout, "rel-new", "n" * 40, pool="live-venv")
    (layout.host_home / "shared" / "venvs" / "orphan").mkdir(parents=True)
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-prev")
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-old")
    return layout


def _launchd_run(
    calls: list[list[str]], layout: HostLayout, *, stale_web: bool = False
) -> SubprocessRunner:
    pids: dict[str, int] = {}
    web_roots: dict[int, Path] = {}

    def run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            pid = pids.get(args[2])
            return (0, f"state = running\npid = {pid}\n") if pid else (113, "")
        if args[:2] == ["launchctl", "bootout"]:
            _ = pids.pop(args[2], None)
        if args[:2] == ["launchctl", "bootstrap"]:
            label = Path(args[3]).stem
            pid = len(calls)
            pids[f"gui/501/{label}"] = pid
            if label == "io.meiva.web.mini":
                release = layout.current_link.resolve()
                if stale_web and release.name == "rel-new":
                    release = layout.releases_dir / "rel-old"
                web_roots[pid] = release / "ui" / "web"
        if args[0] == "kill":
            return 1, ""
        if args[0] == "/usr/sbin/lsof":
            if "-d" in args:
                return 0, f"n{web_roots[int(args[4])]}\n"
            return 0, "n127.0.0.1:8290\n"
        return 0, ""

    return run


@pytest.mark.parametrize("previous_web_healthy", [True, False])
async def test_peer_rollback_uses_committed_updater_and_verifies_previous_web(
    tmp_path: Path, previous_web_healthy: bool
) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path)
    current = layout.releases_dir / "rel-new"
    previous = layout.releases_dir / "rel-prev"
    (current / "services").mkdir()
    (current / ".venv" / "bin").mkdir()
    (current / ".venv" / "bin" / "python").touch()
    for release, digit in ((current, "2"), (previous, "1")):
        record = ReleaseRecord(
            commit=digit * 40, code_version=int(digit), committed_at=_NOW.isoformat()
        )
        _ = (release / RELEASE_RECORD).write_text(record.to_json())
    atomic_symlink(layout.current_link, current)
    atomic_symlink(layout.previous_link, previous)
    status_path = layout.deploy_runs_dir / "rel-new.json"
    write_deploy_status(
        status_path,
        DeployResult("rel-new", "active", str(current), str(previous), None, "committed"),
        now=_NOW,
        extra={"ok": True},
    )
    trust = verify_document(
        signed_membership(
            nodes=(
                NodeKey("air", public_key(KEYS["air"])),
                NodeKey("mini", public_key(KEYS["mini"])),
            )
        )
    )
    calls: list[list[str]] = []
    run = _launchd_run(calls, layout)
    peer = PeerDeployService(
        host_home=layout.host_home,
        config_path=Path(spec.config_path),
        user_home=Path(spec.user_home),
        local_node=spec.node_name,
        port=spec.port,
        uid=spec.uid,
        darwin=False,
        deploy_config=LocalDeployConfig(
            python_bin=Path("/usr/local/bin/python3.12"),
            uv_bin=Path("/usr/local/bin/uv"),
            node_bin=Path("/usr/local/bin/node"),
            pnpm_bin=Path("/usr/local/bin/pnpm"),
            host_label=spec.host_label,
            web_label=spec.web_label,
            keep_releases=1,
            controller_nodes=("air",),
        ),
        read_trust=lambda: trust,
        clock=lambda: _NOW,
        mint_nonce=lambda: "unused-nonce",
        run_subprocess=run,
    )
    req = DeployActionRequest(
        cluster=CLUSTER,
        target_node="mini",
        action="rollback_committed",
        release_id="rel-new",
        source_node="air",
        issued_at_ms=int(_NOW.timestamp() * 1000),
        nonce="rollback-test-1",
        force=True,
        health_timeout_s=0.5,
        web_health_timeout_s=0.5,
    )
    signed = sign_deploy_action(req, KEYS["air"].sign, signer_kind="node", signer_node="air")
    reply = await peer.handle_decide(signed.model_dump_json().encode())
    assert reply[0] == 200, reply[1]
    run_id = rollback_run_id("rel-new")
    label = deploy_plist_label("mini", run_id)
    agents_dir = Path(spec.user_home) / "Library" / "LaunchAgents"
    plist_path = agents_dir / f"{label}.plist"
    plist = _OBJ.validate_python(plistlib.loads(plist_path.read_bytes()))
    assert _OBJ.validate_python(plist["EnvironmentVariables"])["PYTHONPATH"] == str(current)
    scheduled = load_activate_spec(layout.deploy_runs_dir / f"{run_id}.spec.json")
    assert scheduled.rollback_from == "rel-new" and scheduled.release_id == "rel-prev"
    assert (
        reap_stale_deploy_plists(
            host_home=layout.host_home,
            user_home=Path(spec.user_home),
            node="mini",
            uid=501,
            run_subprocess=run,
        )
        == ()
    )

    def probe_web(url: str, _timeout: float) -> bool:
        assert url == "http://127.0.0.1:8290/login"
        return previous_web_healthy or layout.current_link.resolve() == current

    result = run_transient_update(
        scheduled,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=run,
        probe_health=lambda _u, _t: (True, "1" * 40),
        probe_url=probe_web,
    )
    doc = read_deploy_status(layout.deploy_runs_dir / f"{run_id}.json")
    assert doc is not None and not doc["prune_pending"] and doc["status"] == result.status
    assert result.release_id == run_id
    assert result.status == ("rolled_back" if previous_web_healthy else "failed")
    assert layout.current_link.resolve() == (previous if previous_web_healthy else current)
    assert (layout.releases_dir / "rel-old").is_dir()


def test_status_is_active_before_prune_runs_and_prune_is_recorded_async(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path)
    status_path = layout.deploy_runs_dir / "rel-new.json"
    observed: dict[str, object] = {}

    def spying(release_id: str, keep: int, lay: HostLayout) -> dict[str, list[str]]:
        doc = read_deploy_status(status_path)
        assert doc is not None
        observed["status_at_prune_start"] = doc["status"]
        observed["pending"] = doc["prune_pending"]
        observed["stage_names"] = {x["name"] for x in _stages_of(doc)}
        return deploy_prune.prune_superseded(release_id, keep, lay)

    calls: list[list[str]] = []
    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=_launchd_run(calls, layout),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
        prune=spying,
    )
    assert res.status == "active"
    # The controller-visible terminal status landed before any prune work began.
    assert observed["status_at_prune_start"] == "active"
    assert observed["pending"] is True
    assert {"backup", "bootstrap", "healthz", "web_ready"} <= set(
        TypeAdapter(set[str]).validate_python(observed["stage_names"])
    )
    _assert_prune_recorded(layout, status_path)


def _assert_prune_recorded(layout: HostLayout, status_path: Path) -> None:
    doc = read_deploy_status(status_path)
    assert doc is not None
    assert doc["prune_pending"] is False
    prune = TypeAdapter(dict[str, object]).validate_python(doc["prune"])
    assert prune["status"] == "ok" and isinstance(prune["prune_s"], float)
    prune_stage = next(s for s in _stages_of(doc) if s["name"] == "prune")
    assert prune_stage["status"] == "ok"
    assert "prune_s" in TypeAdapter(dict[str, float]).validate_python(doc["timings"])
    assert not (layout.releases_dir / "rel-old").exists()  # old release really pruned
    pools = {p.name for p in (layout.host_home / "shared" / "venvs").iterdir()}
    assert pools == {"live-venv"}  # unreferenced pool entries are collected
    events = deploy_timings.events_path_for(status_path).read_text()
    assert '"name": "prune"' in events


def test_prune_failure_never_changes_the_active_outcome(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path)

    def explode(_release_id: str, _keep: int, _l: HostLayout) -> dict[str, list[str]]:
        raise OSError("disk gone")

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=_launchd_run([], layout),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
        prune=explode,
    )
    assert res.status == "active"
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None and doc["status"] == "active"
    assert TypeAdapter(dict[str, object]).validate_python(doc["prune"])["status"] == "failed"


def test_graceful_restart_reports_bootout_and_bootstrap_phases() -> None:
    phases: list[str] = []
    pids = iter(["\tpid = 11\n", "\tstate = not running\n"])

    def run(args: Sequence[str], _env: dict[str, str] | None, **_k: object) -> tuple[int, str]:
        if args[:2] == ["launchctl", "print"]:
            return 0, next(pids)
        return 0, ""

    class _Scope:
        def __init__(self, name: str) -> None:
            phases.append(name)

        def __enter__(self) -> None:
            return None

        def __exit__(self, *_a: object) -> None:
            return None

    graceful_restart_launchd_service(
        "gui/501/x", run_subprocess=run, sleep=lambda _s: None, monotonic=_Ticker(), phase=_Scope
    )
    assert phases == ["bootout", "bootstrap"]


def test_reap_skips_updater_that_is_still_pruning(tmp_path: Path) -> None:
    host = tmp_path / "host"
    agents = tmp_path / "user" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    label = deploy_plist_label("mini", "rel-busy")
    _ = (agents / f"{label}.plist").write_bytes(b"<plist/>")
    runs = host / "state" / "deploy-runs"
    runs.mkdir(parents=True)
    _ = (runs / "rel-busy.json").write_text('{"status":"active","prune_pending":true}\n')

    def run(args: Sequence[str], _env: dict[str, str] | None, **_k: object) -> tuple[int, str]:
        if args[:2] == ["launchctl", "print"]:
            return 0, "\tstate = running\n\tpid = 4242\n"
        return 0, ""

    reaped = reap_stale_deploy_plists(
        host_home=host, user_home=tmp_path / "user", node="mini", uid=501, run_subprocess=run
    )
    assert reaped == ()
    assert (agents / f"{label}.plist").exists()


def _activate(
    tmp_path: Path,
    *,
    changed: tuple[str, ...] | None,
    force: bool = False,
    posts: list[tuple[str, dict[str, object]]] | None = None,
    post_status: int = 200,
    probe_url_ok: bool = True,
    stale_web: bool = False,
    post_body: dict[str, object] | None = None,
) -> tuple[DeployResult, list[list[str]], dict[str, object], HostLayout]:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path, force=force)
    calls: list[list[str]] = []
    seen = [] if posts is None else posts

    def post(
        url: str, body: dict[str, object] | object, _t: str | None, _s: float
    ) -> tuple[int, dict[str, object]]:
        seen.append((url, dict(TypeAdapter(dict[str, object]).validate_python(body))))
        return post_status, post_body or {"ready_at": _NOW.timestamp() + 1.5}

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=_launchd_run(calls, layout, stale_web=stale_web),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: probe_url_ok or layout.current_link.resolve().name == "rel-prev",
        http_post=post,
        diff_paths=lambda *_a, **_k: changed,
    )
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    return res, calls, doc, layout


def _launchctl_labels(calls: list[list[str]]) -> set[str]:
    return {arg for c in calls if c[0] == "launchctl" for arg in c if "io.meiva" in arg}


def test_release_marker_only_change_restarts_every_release_service(tmp_path: Path) -> None:
    posts: list[tuple[str, dict[str, object]]] = []
    res, calls, doc, layout = _activate(tmp_path, changed=(".meiva-release.json",), posts=posts)
    assert res.status == "active"
    assert doc["restarted_services"] == ["host", "web", "browser", "browser-mcp"]
    assert doc["changed_paths_count"] == 1
    for label in (
        "host.mini",
        "web.mini",
        "host.mini.sidecar.browser",
        "host.mini.sidecar.browser-mcp",
    ):
        assert ["launchctl", "bootout", f"gui/501/io.meiva.{label}"] in calls
    assert posts[0][0] == "http://127.0.0.1:18281/host-local/quiesce"
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"


def test_stale_web_rolls_back_every_service_even_if_http_would_return_200(tmp_path: Path) -> None:
    res, calls, doc, layout = _activate(tmp_path, changed=(), stale_web=True)
    assert res.status == "rolled_back" and doc["ok"] is False
    assert "did not serve /login from rel-new with HTTP 200" in res.message
    assert layout.current_link.resolve() == layout.releases_dir / "rel-prev"
    assert layout.previous_link.resolve() == layout.releases_dir / "rel-old"
    for label in (
        "host.mini",
        "web.mini",
        "host.mini.sidecar.browser",
        "host.mini.sidecar.browser-mcp",
    ):
        assert ["launchctl", "bootout", f"gui/501/io.meiva.{label}"] in calls
    assert calls.count(["launchctl", "bootout", "gui/501/io.meiva.web.mini"]) == 2


def test_host_change_quiesces_backs_up_and_reports_internal_downtime(tmp_path: Path) -> None:
    posts: list[tuple[str, dict[str, object]]] = []
    res, calls, doc, layout = _activate(
        tmp_path, changed=("services/agent_runner/x.py",), posts=posts
    )
    assert res.status == "active"
    assert "gui/501/io.meiva.host.mini" in _launchctl_labels(calls)
    assert posts[0] == ("http://127.0.0.1:18281/host-local/quiesce", {"timeout_s": 120.0})
    assert posts[1][1] == {"status_only": True}
    assert doc["host_downtime_internal_s"] == 1.5
    assert isinstance(doc["host_downtime_external_s"], float)
    assert doc["host_downtime_external_s"] > 0.0
    names = [s["name"] for s in _stages_of(doc)]
    assert names.index("quiesce") < names.index("backup")
    assert (layout.backups_dir / "rel-new").is_dir()


def test_missing_quiesce_endpoint_falls_back_to_drain_and_has_no_internal_downtime(
    tmp_path: Path,
) -> None:
    res, _calls, doc, _layout = _activate(
        tmp_path, changed=("services/agent_runner/x.py",), post_status=404
    )
    assert res.status == "active"
    assert doc["host_downtime_internal_s"] is None


def test_failed_web_readiness_rolls_back_tree_and_restarts_web(tmp_path: Path) -> None:
    res, calls, doc, layout = _activate(tmp_path, changed=("ui/web/app.ts",), probe_url_ok=False)
    assert res.status == "rolled_back"
    assert doc["ok"] is False
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-prev").resolve()
    assert layout.previous_link.resolve() == (layout.releases_dir / "rel-old").resolve()
    restarts = [c for c in calls if c[:3] == ["launchctl", "kickstart", "-k"] or "bootout" in c]
    assert restarts  # web was restarted again on the restored tree


def test_iso_timestamps_from_quiesce_endpoint_give_internal_downtime(tmp_path: Path) -> None:
    body: dict[str, object] = {
        "quiesce_started_at": "2026-12-16T12:00:00Z",
        "ready_at": "2026-12-16T12:00:02.500000+00:00",
    }
    res, _calls, doc, _layout = _activate(
        tmp_path, changed=("services/agent_runner/x.py",), post_body=body
    )
    assert res.status == "active"
    assert doc["host_downtime_internal_s"] == 2.5


def test_unhealthy_web_waiter_reports_health_but_waits_for_controller_rollback(
    tmp_path: Path,
) -> None:
    layout = _activate_env(tmp_path)
    spec = replace(_spec(tmp_path), commit_timeout_s=30.0)
    elapsed = 0.0
    target_probes = 0
    waiting_samples: list[object] = []

    def probe_web(_url: str, _timeout: float) -> bool:
        nonlocal target_probes
        if layout.current_link.resolve().name != "rel-new":
            return True
        target_probes += 1
        return target_probes == 1

    def sleep(secs: float) -> None:
        nonlocal elapsed
        elapsed += secs
        doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
        assert doc is not None and doc["phase"] == "awaiting_commit"
        assert layout.current_link.resolve().name == "rel-new"
        waiting_samples.append(doc["healthy"])
        if len(waiting_samples) == 4:
            _ = deploy_decision_path(layout, "rel-new").write_text("rollback")

    result = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=lambda: elapsed,
        sleep=sleep,
        run_subprocess=_launchd_run([], layout),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=probe_web,
    )
    assert waiting_samples == [False] * 4
    assert result.status == "rolled_back" and "controller rolled the fleet back" in result.message
    assert layout.current_link.resolve().name == "rel-prev"
    assert (layout.releases_dir / "rel-old").is_dir()
