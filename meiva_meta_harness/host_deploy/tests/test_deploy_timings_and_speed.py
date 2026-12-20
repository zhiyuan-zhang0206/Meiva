from __future__ import annotations

import json
import logging
import plistlib
import re
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD
from meiva_meta_harness.host.net.peer_exchange import HostQuiesceReply
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy import deploy_prune, deploy_timings
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_deploy.contracts import (
    ActivateSpec,
    DeployResult,
    HostLayout,
    SubprocessRunner,
)
from meiva_meta_harness.host_deploy.deploy_inputs import (
    backend_lock_digest,
    read_input_marker,
    tree_digest,
    write_input_marker,
)
from meiva_meta_harness.host_deploy.deploy_timings import (
    StageRecorder,
    configure_deploy_logging,
    merge_into_status,
    summarize_timings,
)
from meiva_meta_harness.host_deploy.fs_ops import (
    atomic_symlink,
    read_deploy_status,
    write_deploy_status,
)
from meiva_meta_harness.host_deploy.launchd import reap_stale_deploy_plists
from meiva_meta_harness.host_deploy.plist import deploy_plist_label, sidecar_plist_label
from meiva_meta_harness.host_deploy.updater import run_transient_update

_NODE_JSON = '{"node":"mini"}'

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
    result = DeployResult("rel-x", "active", None, None, "ok")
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
        modules = layout.host_home / "shared" / "node_modules" / pool / "node_modules"
        modules.mkdir(parents=True, exist_ok=True)
        web = release / "ui/web"
        web.mkdir(parents=True)
        (web / "node_modules").symlink_to(modules)


def _spec(tmp_path: Path, *, force: bool = True) -> ActivateSpec:
    home = tmp_path / "host"
    agents = tmp_path / "user" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist = agents / "deploy.plist"
    _ = plist.write_bytes(b"<plist/>")
    for label in ("io.meiva.host.mini", "io.meiva.web.mini"):
        _ = (agents / f"{label}.plist").write_text("", encoding="utf-8")
    browser_label = sidecar_plist_label("mini", "browser")
    _ = (agents / f"{browser_label}.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": browser_label,
                "ProgramArguments": [
                    "/usr/bin/browser-unit",
                    "--machine-name",
                    "mini",
                ],
            }
        )
    )
    cfg = home / "host.json"
    _ = cfg.write_text(_NODE_JSON, encoding="utf-8")
    deploy = LocalDeployConfig(
        python_bin=Path("/opt/toolchain/bin/python"),
        uv_bin=Path("/opt/uv"),
        node_bin=Path("/opt/node"),
        pnpm_bin=Path("/opt/pnpm"),
        host_label="io.meiva.host.mini",
        web_label="io.meiva.web.mini",
        browser_port=8280,
        web_port=8290,
        host=HostUnitConfig(browser_session_db=home / "state" / "sessions.sqlite3"),
    )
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
        deploy=deploy,
    )


def _activate_env(tmp_path: Path) -> HostLayout:
    layout = HostLayout(tmp_path / "host")
    _seed_release(layout, "rel-old", "o" * 40, pool="old-web-deps")
    _seed_release(layout, "rel-prev", "p" * 40, pool="live-web-deps")
    _seed_release(layout, "rel-new", "n" * 40, pool="live-web-deps")
    (layout.host_home / "shared" / "node_modules" / "orphan").mkdir(parents=True)
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-prev")
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-old")
    return layout


def _probe_commands(layout: HostLayout, *, stale_web: bool = False) -> SubprocessRunner:
    def run(
        args: Sequence[str],
        _env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        if args[0] == "/usr/sbin/lsof":
            if "-d" in args:
                release = layout.current_link.resolve()
                if stale_web and release.name == "rel-new":
                    release = layout.releases_dir / "rel-old"
                return 0, f"n{release / 'ui' / 'web'}\n"
            return 0, "n127.0.0.1:8290\n"
        return 0, ""

    return run


def test_status_is_active_before_prune_runs_and_prune_is_recorded_async(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path)
    status_path = layout.deploy_runs_dir / "rel-new.json"
    observed: dict[str, object] = {}

    def spying(keep: int, lay: HostLayout) -> dict[str, list[str]]:
        doc = read_deploy_status(status_path)
        assert doc is not None
        observed["status_at_prune_start"] = doc["status"]
        observed["pending"] = doc["prune_pending"]
        observed["stage_names"] = {x["name"] for x in _stages_of(doc)}
        return deploy_prune.prune_superseded(keep, lay)

    supervisor = FakeProcessSupervisor()
    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=_probe_commands(layout),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
        prune=spying,
    )
    assert res.status == "active"
    # The controller-visible terminal status landed before any prune work began.
    assert observed["status_at_prune_start"] == "active"
    assert observed["pending"] is True
    assert {"diff", "bootstrap", "healthz", "web_ready"} <= set(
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
    pools = {p.name for p in (layout.host_home / "shared" / "node_modules").iterdir()}
    assert pools == {"live-web-deps"}  # unreferenced pool entries are collected
    events = deploy_timings.events_path_for(status_path).read_text()
    assert '"name": "prune"' in events


def test_prune_failure_never_changes_the_active_outcome(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path)

    def explode(_keep: int, _l: HostLayout) -> dict[str, list[str]]:
        raise OSError("disk gone")

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=FakeProcessSupervisor(),
        run_subprocess=_probe_commands(layout),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
        prune=explode,
    )
    assert res.status == "active"
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None and doc["status"] == "active"
    assert TypeAdapter(dict[str, object]).validate_python(doc["prune"])["status"] == "failed"


def test_reap_skips_updater_that_is_still_pruning(tmp_path: Path) -> None:
    host = tmp_path / "host"
    agents = tmp_path / "user" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    label = deploy_plist_label("mini", "rel-busy")
    _ = (agents / f"{label}.plist").write_bytes(b"<plist/>")
    runs = host / "state" / "deploy-runs"
    runs.mkdir(parents=True)
    _ = (runs / "rel-busy.json").write_text('{"status":"active","prune_pending":true}\n')

    service = ServiceRef(label, 501)
    supervisor = FakeProcessSupervisor(initial={service: ProcessStatus(ServiceState.RUNNING, 4242)})
    reaped = reap_stale_deploy_plists(
        host_home=host,
        user_home=tmp_path / "user",
        node="mini",
        uid=501,
        supervisor=supervisor,
    )
    assert reaped == ()
    assert (agents / f"{label}.plist").exists()


def _quiesce_reply(
    *, ready_at: str | None = None, quiesce_started_at: str | None = None
) -> dict[str, object]:
    return HostQuiesceReply(
        ok=True,
        quiescing=True,
        drained=True,
        running_turns=0,
        ready_at=ready_at or "2026-12-16T12:00:01.500000+00:00",
        quiesce_started_at=quiesce_started_at,
    ).model_dump(mode="json")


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
    fail_install: bool = False,
) -> tuple[DeployResult, FakeProcessSupervisor, dict[str, object], HostLayout]:
    layout = _activate_env(tmp_path)
    if fail_install:
        entrypoint = (
            layout.releases_dir / "rel-new" / "meiva_meta_harness" / "entrypoints" / "node_entry.py"
        )
        entrypoint.parent.mkdir(parents=True)
        _ = entrypoint.write_text("# new entrypoint\n", encoding="utf-8")
        _ = (layout.host_home / "bin").write_text("blocked", encoding="utf-8")
    spec = _spec(tmp_path, force=force)
    supervisor = FakeProcessSupervisor()
    seen = [] if posts is None else posts

    def post(
        url: str, body: dict[str, object] | object, _t: str | None, _s: float
    ) -> tuple[int, dict[str, object]]:
        seen.append((url, dict(TypeAdapter(dict[str, object]).validate_python(body))))
        return post_status, post_body or _quiesce_reply()

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=_probe_commands(layout, stale_web=stale_web),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: probe_url_ok or layout.current_link.resolve().name == "rel-prev",
        http_post=post,
        diff_paths=lambda *_a, **_k: changed,
    )
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    return res, supervisor, doc, layout


def _reloaded_labels(supervisor: FakeProcessSupervisor) -> list[str]:
    return [call.service.label for call in supervisor.calls if call.action == "reload"]


def test_update_renders_and_installs_sidecar_specs_before_restart(
    tmp_path: Path,
) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path)
    browser_label = sidecar_plist_label("mini", "browser")
    browser_plist = Path(str(spec.launch_agents_dir)) / f"{browser_label}.plist"
    _ = browser_plist.write_bytes(
        plistlib.dumps(
            {
                "Label": browser_label,
                "ProgramArguments": [
                    "/usr/bin/browser-unit",
                    "--machine-name",
                    "   ",
                ],
            }
        )
    )
    supervisor = FakeProcessSupervisor()
    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=_probe_commands(layout),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
        http_post=lambda _u, _b, _t, _s: (200, _quiesce_reply()),
        diff_paths=lambda *_a, **_k: (),
    )
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert res.status == "active" and doc is not None and doc["ok"] is True
    rendered = _OBJ.validate_python(plistlib.loads(browser_plist.read_bytes()))
    args = TypeAdapter(list[str]).validate_python(rendered["ProgramArguments"])
    assert "meiva_meta_harness.desktop.browser.daemon" in args
    assert args[-2:] == ["--machine-name", "mini"]
    installed = {call.service.label for call in supervisor.calls if call.action == "install"}
    assert installed == {
        "io.meiva.host.mini",
        "io.meiva.web.mini",
        browser_label,
    }
    assert _reloaded_labels(supervisor) == [
        "io.meiva.host.mini",
        "io.meiva.web.mini",
        browser_label,
    ]
    assert doc["restarted_services"] == ["host", "web", "browser"]


def test_update_fails_before_any_change_when_a_sidecar_spec_cannot_be_built(
    tmp_path: Path,
) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path)
    memory_label = sidecar_plist_label("mini", "memory-search")
    memory_plist = Path(str(spec.launch_agents_dir)) / f"{memory_label}.plist"
    _ = memory_plist.write_bytes(plistlib.dumps({"Label": memory_label}))
    supervisor = FakeProcessSupervisor()
    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=_probe_commands(layout),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
        http_post=lambda _u, _b, _t, _s: (200, _quiesce_reply()),
        diff_paths=lambda *_a, **_k: (),
    )
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert res.status == "failed" and doc is not None and doc["ok"] is False
    assert "memory-search sidecar spec requires" in res.message
    assert layout.current_link.resolve() == layout.releases_dir / "rel-prev"
    assert layout.previous_link.resolve() == layout.releases_dir / "rel-old"
    assert doc["restarted_services"] == [] and doc["failed_service"] is None
    assert [call.action for call in supervisor.calls] == ["remove"]


def test_release_marker_only_change_restarts_every_release_service(tmp_path: Path) -> None:
    posts: list[tuple[str, dict[str, object]]] = []
    res, supervisor, doc, layout = _activate(
        tmp_path, changed=(".meiva-release.json",), posts=posts
    )
    assert res.status == "active"
    assert doc["restarted_services"] == ["host", "web", "browser"]
    assert doc["changed_paths_count"] == 1
    assert _reloaded_labels(supervisor) == [
        "io.meiva.host.mini",
        "io.meiva.web.mini",
        "io.meiva.host.mini.sidecar.browser",
    ]
    assert posts[0][0] == "http://127.0.0.1:18281/host-local/quiesce"
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"


def test_stale_web_fails_the_update_even_if_http_would_return_200(tmp_path: Path) -> None:
    res, supervisor, doc, layout = _activate(tmp_path, changed=(), stale_web=True)
    assert res.status == "failed" and doc["ok"] is False
    assert "did not serve /login from rel-new with HTTP 200" in res.message
    # The update stops where it is: nothing flips back and nothing after the web is restarted.
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"
    assert layout.previous_link.resolve() == layout.releases_dir / "rel-prev"
    assert doc["restarted_services"] == ["host", "web"] and doc["failed_service"] == "web"
    assert _reloaded_labels(supervisor) == ["io.meiva.host.mini", "io.meiva.web.mini"]


def test_host_change_quiesces_and_reports_internal_downtime(tmp_path: Path) -> None:
    posts: list[tuple[str, dict[str, object]]] = []
    res, supervisor, doc, _layout = _activate(tmp_path, changed=("services/x.py",), posts=posts)
    assert res.status == "active"
    assert "io.meiva.host.mini" in _reloaded_labels(supervisor)
    assert posts[0] == ("http://127.0.0.1:18281/host-local/quiesce", {"timeout_s": 120.0})
    assert posts[1][1] == {"status_only": True}
    assert doc["host_downtime_internal_s"] == 1.5
    assert isinstance(doc["host_downtime_external_s"], float)
    assert doc["host_downtime_external_s"] > 0.0
    names = [s["name"] for s in _stages_of(doc)]
    assert "quiesce" in names


def test_failure_after_quiesce_before_host_reload_reports_left_quiesced(tmp_path: Path) -> None:
    res, _calls, doc, layout = _activate(tmp_path, changed=("services/x.py",), fail_install=True)
    assert res.status == "failed"
    assert doc["ok"] is False
    assert doc["quiesced"] is True
    assert doc["restarted_services"] == [] and doc["failed_service"] is None
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"


def test_missing_quiesce_endpoint_aborts_activation(
    tmp_path: Path,
) -> None:
    res, _calls, doc, layout = _activate(
        tmp_path,
        changed=("services/x.py",),
        post_status=404,
        post_body={"error": "quiesce route missing"},
    )
    assert res.status == "failed"
    assert "HTTP 404" in str(doc) and "quiesce route missing" in str(doc)
    assert layout.current_link.resolve() == layout.releases_dir / "rel-prev"


def test_failed_web_readiness_leaves_the_tree_on_the_new_release(tmp_path: Path) -> None:
    res, _calls, doc, layout = _activate(tmp_path, changed=("ui/web/app.ts",), probe_url_ok=False)
    assert res.status == "failed"
    assert doc["ok"] is False
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-new").resolve()
    assert layout.previous_link.resolve() == (layout.releases_dir / "rel-prev").resolve()
    assert doc["quiesced"] is False
    assert (layout.releases_dir / "rel-old").is_dir() and (
        layout.releases_dir / "rel-prev"
    ).is_dir()


def test_iso_timestamps_from_quiesce_endpoint_give_internal_downtime(tmp_path: Path) -> None:
    body = _quiesce_reply(
        quiesce_started_at="2026-12-16T12:00:00Z",
        ready_at="2026-12-16T12:00:02.500000+00:00",
    )
    res, _calls, doc, _layout = _activate(tmp_path, changed=("services/x.py",), post_body=body)
    assert res.status == "active"
    assert doc["host_downtime_internal_s"] == 2.5
