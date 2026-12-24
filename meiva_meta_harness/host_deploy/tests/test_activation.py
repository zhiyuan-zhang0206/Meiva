from __future__ import annotations

import plistlib
import threading
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host.net.peer_exchange import HostQuiesceReply
from meiva_meta_harness.host_deploy import deploy_prune
from meiva_meta_harness.host_deploy.config import (
    HostUnitConfig,
    LocalDeployConfig,
)
from meiva_meta_harness.host_deploy.contracts import (
    DeployResult,
    HostLayout,
)
from meiva_meta_harness.host_deploy.deploy_inputs import INPUT_MARKER, tree_digest
from meiva_meta_harness.host_deploy.fs_ops import (
    atomic_symlink,
    read_deploy_status,
)
from meiva_meta_harness.host_deploy.host_check import SettingsRead
from meiva_meta_harness.host_deploy.installed import find_installed
from meiva_meta_harness.host_deploy.plist import sidecar_plist_label
from meiva_meta_harness.host_deploy.tests.service_fixture import (
    DEFAULT_PORT,
    RunningServices,
    install_and_run,
    write_host_json,
)
from meiva_meta_harness.host_deploy.tests.unit_fixture import units_of
from meiva_meta_harness.host_deploy.updater import ActivateSpec, run_transient_update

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
    _ = (root / INPUT_MARKER).write_text("{}")
    assert tree_digest(root) == base
    _ = (root / "src" / "a.ts").write_text("changed")
    assert tree_digest(root) != base


# --- activate: post-active prune and full release cutover -----------------------------


def _seed_release(layout: HostLayout, rel: str, commit: str, *, pool: str | None = None) -> None:
    release = layout.releases_dir / rel
    release.mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(commit, 1, "2026-12-16T00:00:00+00:00").to_json(),
        encoding="utf-8",
    )
    if pool is not None:
        modules = layout.host_home / "shared" / "node_modules" / pool / "node_modules"
        modules.mkdir(parents=True, exist_ok=True)
        web = release / "ui/web"
        web.mkdir(parents=True)
        (web / "node_modules").symlink_to(modules)


def _spec(tmp_path: Path, *, force: bool = True) -> tuple[ActivateSpec, RunningServices]:
    """A running host with a web server and a browser, and the activation that is to follow."""
    home = tmp_path / "host"
    agents = tmp_path / "user" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    _ = write_host_json(home, port=18270)
    supervisor = RunningServices(home)
    _ = install_and_run(supervisor, agents, "meiva.host.mini")
    _ = install_and_run(supervisor, agents, "meiva.web.mini", web_port=8290)
    _ = install_and_run(supervisor, agents, sidecar_plist_label("mini", "browser"))
    supervisor.calls.clear()
    _ = write_host_json(home, port=18281)
    deploy = LocalDeployConfig(
        python_bin=Path("/opt/toolchain/bin/python"),
        uv_bin=Path("/opt/uv"),
        node_bin=Path("/opt/node"),
        pnpm_bin=Path("/opt/pnpm"),
        host_label="meiva.host.mini",
        web_label="meiva.web.mini",
        browser_port=8280,
        web_port=8290,
        host=HostUnitConfig(browser_session_db=home / "state" / "sessions.sqlite3"),
    )
    spec = ActivateSpec(
        release_id="rel-new",
        commit_sha="2" * 40,
        host_home=str(home),
        user_home=str(tmp_path / "user"),
        launch_agents_dir=str(agents),
        uid=501,
        web_port=8290,
        units=units_of(deploy, home=home, user_home=tmp_path / "user", agents=agents),
        installed=find_installed(agents, home, uid=501),
        settings=SettingsRead(home / "host.json", (home / "host.json").read_bytes(), DEFAULT_PORT),
        keep_releases=1,
        force=force,
        health_timeout_s=0.5,
        web_health_timeout_s=0.5,
    )
    return spec, supervisor


_DEFAULT_SIDECARS = ("browser", "computer-mcp", "mcp-daemon", "pty-sessions")
_DEFAULT_SIDECAR_LABELS = tuple(sidecar_plist_label("mini", kind) for kind in _DEFAULT_SIDECARS)


def _activate_env(tmp_path: Path) -> HostLayout:
    layout = HostLayout(tmp_path / "host")
    _seed_release(layout, "rel-old", "0" * 40, pool="old-web-deps")
    _seed_release(layout, "rel-prev", "1" * 40, pool="live-web-deps")
    _seed_release(layout, "rel-new", "2" * 40, pool="live-web-deps")
    (layout.host_home / "shared" / "node_modules" / "orphan").mkdir(parents=True)
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-prev")
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-old")
    return layout


def test_status_is_active_before_prune_runs_and_prune_is_recorded_async(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec, supervisor = _spec(tmp_path)
    status_path = layout.deploy_runs_dir / "rel-new.json"
    observed: dict[str, object] = {}

    def spying(keep: int, lay: HostLayout) -> dict[str, list[str]]:
        doc = read_deploy_status(status_path)
        assert doc is not None
        observed["status_at_prune_start"] = doc["status"]
        observed["pending"] = doc["prune_pending"]
        return deploy_prune.prune_superseded(keep, lay)

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=supervisor.run,
        probe_health=supervisor.health,
        probe_url=supervisor.page,
        prune=spying,
    )
    assert res.status == "active"
    # The controller-visible terminal status landed before any prune work began.
    assert observed["status_at_prune_start"] == "active"
    assert observed["pending"] is True
    _assert_prune_recorded(layout, status_path)


def _assert_prune_recorded(layout: HostLayout, status_path: Path) -> None:
    doc = read_deploy_status(status_path)
    assert doc is not None
    assert doc["prune_pending"] is False
    prune = TypeAdapter(dict[str, object]).validate_python(doc["prune"])
    assert prune["status"] == "ok"
    assert not (layout.releases_dir / "rel-old").exists()  # old release really pruned
    pools = {p.name for p in (layout.host_home / "shared" / "node_modules").iterdir()}
    assert pools == {"live-web-deps"}  # unreferenced pool entries are collected


def test_prune_failure_never_changes_the_active_outcome(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec, supervisor = _spec(tmp_path)

    def explode(_keep: int, _l: HostLayout) -> dict[str, list[str]]:
        raise OSError("disk gone")

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=supervisor.run,
        probe_health=supervisor.health,
        probe_url=supervisor.page,
        prune=explode,
    )
    assert res.status == "active"
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None and doc["status"] == "active"
    assert TypeAdapter(dict[str, object]).validate_python(doc["prune"])["status"] == "failed"


def _quiesce_reply() -> dict[str, object]:
    return HostQuiesceReply(ok=True, quiescing=True, drained=True, running_turns=0).model_dump(
        mode="json"
    )


def _activate(
    tmp_path: Path,
    *,
    force: bool = False,
    posts: list[tuple[str, dict[str, object]]] | None = None,
    post_status: int = 200,
    web_fails: bool = False,
    post_body: dict[str, object] | None = None,
    fail_install: bool = False,
) -> tuple[DeployResult, RunningServices, dict[str, object], HostLayout]:
    layout = _activate_env(tmp_path)
    if fail_install:
        _ = (layout.host_home / "bin").write_text("blocked", encoding="utf-8")
    spec, supervisor = _spec(tmp_path, force=force)
    supervisor.web_fails = web_fails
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
        run_subprocess=supervisor.run,
        probe_health=supervisor.health,
        probe_url=supervisor.page,
        http_post=post,
    )
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    return res, supervisor, doc, layout


def _reloaded_labels(supervisor: RunningServices) -> list[str]:
    return [call.service.label for call in supervisor.calls if call.action == "reload"]


def test_update_renders_and_installs_sidecar_specs_before_restart(
    tmp_path: Path,
) -> None:
    layout = _activate_env(tmp_path)
    spec, supervisor = _spec(tmp_path)
    browser_label = sidecar_plist_label("mini", "browser")
    browser_plist = Path(str(spec.launch_agents_dir)) / f"{browser_label}.plist"
    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=supervisor.run,
        probe_health=supervisor.health,
        probe_url=supervisor.page,
        http_post=lambda _u, _b, _t, _s: (200, _quiesce_reply()),
    )
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert res.status == "active" and doc is not None and doc["ok"] is True
    rendered = _OBJ.validate_python(plistlib.loads(browser_plist.read_bytes()))
    args = TypeAdapter(list[str]).validate_python(rendered["ProgramArguments"])
    assert "meiva_meta_harness.desktop.browser.daemon" in args
    assert args[-2:] == ["--machine-name", "mini"]
    assert set(_reloaded_labels(supervisor)) == {
        "meiva.host.mini",
        "meiva.web.mini",
        *_DEFAULT_SIDECAR_LABELS,
    }
    assert _reloaded_labels(supervisor) == [
        "meiva.host.mini",
        "meiva.web.mini",
        *_DEFAULT_SIDECAR_LABELS,
    ]
    assert doc["restarted_services"] == ["host", "web", *_DEFAULT_SIDECARS]


def test_every_activation_restarts_every_release_service(tmp_path: Path) -> None:
    posts: list[tuple[str, dict[str, object]]] = []
    res, supervisor, doc, layout = _activate(tmp_path, posts=posts)
    assert res.status == "active"
    assert doc["restarted_services"] == ["host", "web", *_DEFAULT_SIDECARS]
    assert _reloaded_labels(supervisor) == [
        "meiva.host.mini",
        "meiva.web.mini",
        *_DEFAULT_SIDECAR_LABELS,
    ]
    assert posts[0][0] == "http://127.0.0.1:18270/host-local/quiesce"
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"


def test_a_web_server_that_does_not_serve_is_reported_and_the_update_goes_on(
    tmp_path: Path,
) -> None:
    res, supervisor, doc, layout = _activate(tmp_path, web_fails=True)
    line = "web: it does not serve /login from rel-new with HTTP 200"
    assert res.status == "active" and doc["ok"] is True
    assert res.degraded == (line,) and doc["degraded"] == [line]
    assert line in res.message
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"
    assert doc["restarted_services"] == ["host", "web", *_DEFAULT_SIDECARS]
    assert "failed_service" not in doc
    assert _reloaded_labels(supervisor)[-1] == _DEFAULT_SIDECAR_LABELS[-1]


def test_a_failure_after_the_host_stopped_says_so(tmp_path: Path) -> None:
    res, supervisor, doc, layout = _activate(tmp_path, fail_install=True)
    assert res.status == "failed" and doc["ok"] is False
    assert doc["host_state"] == "stopped" and supervisor.hosts() == []
    assert doc["restarted_services"] == [] and doc["failed_service"] is None
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"
    assert res.message.endswith(
        "rel-new is active and the Host is stopped; `meiva start` starts it"
    )


def test_missing_quiesce_endpoint_aborts_activation(
    tmp_path: Path,
) -> None:
    res, supervisor, doc, layout = _activate(
        tmp_path,
        post_status=404,
        post_body={"error": "quiesce route missing"},
    )
    assert res.status == "failed"
    assert "HTTP 404" in str(doc) and "quiesce route missing" in str(doc)
    assert layout.current_link.resolve() == layout.releases_dir / "rel-prev"
    assert supervisor.hosts() != [] and doc["host_state"] == "asked to stop"
    assert res.message.endswith("run `meiva stop`, then `meiva start`")
