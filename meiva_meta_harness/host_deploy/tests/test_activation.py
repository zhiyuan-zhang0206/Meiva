from __future__ import annotations

import os
import plistlib
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host.net.peer_exchange import HostQuiesceReply
from meiva_meta_harness.host.system.process_supervisor import ProcessStatus, ServiceState
from meiva_meta_harness.host_deploy.config import (
    HostUnitConfig,
    LocalDeployConfig,
)
from meiva_meta_harness.host_deploy.contracts import (
    DeployResult,
    HostLayout,
)
from meiva_meta_harness.host_deploy.fs_ops import (
    atomic_symlink,
    read_deploy_status,
)
from meiva_meta_harness.host_deploy.host_check import SettingsRead
from meiva_meta_harness.host_deploy.internal import deploy_prune
from meiva_meta_harness.host_deploy.internal.deploy_inputs import INPUT_MARKER, tree_digest
from meiva_meta_harness.host_deploy.internal.installed import find_installed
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


# --- activate: no sync prune on activation, full release cutover --------------------


def _seed_release(
    layout: HostLayout,
    rel: str,
    commit: str,
    *,
    pool: str | None = None,
    rust_pool: str | None = None,
) -> None:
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
    if rust_pool is not None:
        rust_bin = layout.host_home / "shared" / "rust-builds" / rust_pool / "bin"
        rust_bin.mkdir(parents=True, exist_ok=True)
        _ = (release / ".meiva-rust-build").write_text(rust_pool, encoding="utf-8")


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
        keep_releases=1,
        host=HostUnitConfig(browser_session_db=home / "state" / "sessions.sqlite3"),
    )
    spec = ActivateSpec(
        release_id="rel-new",
        commit_sha="2" * 40,
        host_home=str(home),
        user_home=str(tmp_path / "user"),
        launch_agents_dir=str(agents),
        uid=501,
        deploy=deploy,
        units=units_of(deploy, home=home, user_home=tmp_path / "user", agents=agents),
        installed=find_installed(agents, home, uid=501),
        settings=SettingsRead(home / "host.json", (home / "host.json").read_bytes(), DEFAULT_PORT),
        force=force,
        health_timeout_s=0.5,
        web_health_timeout_s=0.5,
    )
    return spec, supervisor


_DEFAULT_SIDECARS = ("browser", "computer-mcp", "mcp-daemon", "pty-sessions")
_DEFAULT_SIDECAR_LABELS = tuple(sidecar_plist_label("mini", kind) for kind in _DEFAULT_SIDECARS)


def _activate_env(tmp_path: Path) -> HostLayout:
    layout = HostLayout(tmp_path / "host")
    _seed_release(layout, "rel-old", "0" * 40, pool="old-web-deps", rust_pool="old-rust")
    _seed_release(layout, "rel-prev", "1" * 40, pool="live-web-deps", rust_pool="live-rust")
    _seed_release(layout, "rel-new", "2" * 40, pool="live-web-deps", rust_pool="live-rust")
    (layout.host_home / "shared" / "node_modules" / "orphan").mkdir(parents=True)
    (layout.host_home / "shared" / "rust-builds" / "orphan-rust").mkdir(parents=True)
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-prev")
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-old")
    return layout


def test_activation_does_not_prune_and_preserves_stage_prune_summary(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec, supervisor = _spec(tmp_path)
    status_path = layout.deploy_runs_dir / "rel-new.json"
    prior_prune = {"status": "ok", "removed": {"harness": ["0" * 40]}}
    status_path.parent.mkdir(parents=True, exist_ok=True)
    import json

    _ = status_path.write_text(
        json.dumps(
            {
                "release_id": "rel-new",
                "commit_sha": "2" * 40,
                "stage_timings": {"extract_s": 0.1, "prune_s": 0.2, "total_s": 0.3},
                "staged_at": _NOW.isoformat().replace("+00:00", "Z"),
                "prune_pending": False,
                "prune": prior_prune,
            }
        ),
        encoding="utf-8",
    )

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=supervisor.run,
        probe_health=supervisor.health,
        probe_url=supervisor.page,
    )
    assert res.status == "active"
    # Activation never removes old releases or orphan pools synchronously.
    assert (layout.releases_dir / "rel-old").is_dir()
    pools = {p.name for p in (layout.host_home / "shared" / "node_modules").iterdir()}
    assert pools == {"old-web-deps", "live-web-deps", "orphan"}
    doc = read_deploy_status(status_path)
    assert doc is not None
    assert doc["prune_pending"] is False
    assert doc["prune"] == prior_prune
    timings = TypeAdapter(dict[str, object]).validate_python(doc["timings"])
    assert "prune_s" not in timings


def test_prune_superseded_protects_current_previous_and_staged_release(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    _seed_release(layout, "rel-oldest", "9" * 40, pool="stale-deps", rust_pool="stale-rust")
    for idx, name in enumerate(("rel-oldest", "rel-old", "rel-prev", "rel-new")):
        path = layout.releases_dir / name
        os.utime(path, (idx + 1, idx + 1))

    # Even with keep_releases=1 and rel-old oldest among current/previous/new, all three survive.
    os.utime(layout.releases_dir / "rel-old", (1, 1))
    os.utime(layout.releases_dir / "rel-oldest", (2, 2))
    summary = deploy_prune.prune_superseded(1, layout, protected_releases={"rel-new"})
    assert summary["releases"] == ["rel-oldest"]
    assert not (layout.releases_dir / "rel-oldest").exists()
    assert (layout.releases_dir / "rel-old").is_dir()
    assert (layout.releases_dir / "rel-prev").is_dir()
    assert (layout.releases_dir / "rel-new").is_dir()
    assert set(summary["shared_pools"]) == {
        "node_modules/stale-deps",
        "node_modules/orphan",
        "rust-builds/stale-rust",
        "rust-builds/orphan-rust",
    }
    pools = {p.name for p in (layout.host_home / "shared" / "node_modules").iterdir()}
    assert pools == {"old-web-deps", "live-web-deps"}
    rust_pools = {p.name for p in (layout.host_home / "shared" / "rust-builds").iterdir()}
    assert rust_pools == {"old-rust", "live-rust"}


def test_prune_harness_releases_protects_current_previous_and_staged_sha(tmp_path: Path) -> None:
    layout = HostLayout(tmp_path / "host")
    meiva_home = tmp_path / "data"
    sha_unused_old = "0" * 40
    sha_unused_mid = "1" * 40
    sha_prev = "2" * 40
    sha_cur = "3" * 40
    sha_new = "4" * 40
    _seed_release(layout, "rel-prev", sha_prev)
    _seed_release(layout, "rel-cur", sha_cur)
    _seed_release(layout, "rel-new", sha_new)
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-prev")
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-cur")

    harness_releases = meiva_home / "harness" / "releases"
    for sha, ts in (
        (sha_prev, 1),  # oldest mtime, must still be protected via host/previous!
        (sha_unused_old, 2),
        (sha_unused_mid, 3),
        (sha_cur, 4),
        (sha_new, 5),
    ):
        entry = harness_releases / sha
        entry.mkdir(parents=True)
        os.utime(entry, (ts, ts))
    atomic_symlink(meiva_home / "harness" / "current", harness_releases / sha_cur)

    removed = deploy_prune.prune_harness_releases(
        meiva_home,
        layout=layout,
        keep_releases=1,
        protected_shas={sha_new},
    )
    assert set(removed) == {sha_unused_old, sha_unused_mid}
    assert (harness_releases / sha_prev).is_dir()
    assert (harness_releases / sha_cur).is_dir()
    assert (harness_releases / sha_new).is_dir()
    assert not (harness_releases / sha_unused_old).exists()
    assert not (harness_releases / sha_unused_mid).exists()


def test_prune_harness_releases_skips_when_selected_release_lacks_record(tmp_path: Path) -> None:
    layout = HostLayout(tmp_path / "host")
    meiva_home = tmp_path / "data"
    broken_prev = layout.releases_dir / "rel-prev-broken"
    broken_prev.mkdir(parents=True)
    atomic_symlink(layout.previous_link, broken_prev)
    harness_releases = meiva_home / "harness" / "releases"
    stale = harness_releases / ("0" * 40)
    stale.mkdir(parents=True)

    removed = deploy_prune.prune_harness_releases(
        meiva_home,
        layout=layout,
        keep_releases=1,
        protected_shas={"4" * 40},
    )
    assert removed == []
    assert stale.is_dir()


def test_prune_stale_staging_keeps_active_entries_and_unrelated_files(tmp_path: Path) -> None:
    layout = HostLayout(tmp_path / "host")
    staging = layout.deploy_staging_dir
    staging.mkdir(parents=True)
    (staging / "root-stage-stale").mkdir()
    (staging / "root-stage-active").mkdir()
    _ = (staging / "upload-old.tar.gz").write_text("old")
    _ = (staging / "upload-current.tar.gz").write_text("cur")
    _ = (staging / "notes.txt").write_text("keep")

    removed = deploy_prune.prune_stale_staging(
        layout, keep=("upload-current.tar.gz", "root-stage-active")
    )
    assert set(removed) == {"root-stage-stale", "upload-old.tar.gz"}
    assert (staging / "root-stage-active").is_dir()
    assert (staging / "upload-current.tar.gz").is_file()
    assert (staging / "notes.txt").is_file()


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


def test_helper_failure_after_host_health_preserves_activation(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec, supervisor = _spec(tmp_path)
    observed: list[tuple[Path, Path, list[str], bool]] = []

    def fail(release: Path, **_kwargs: object) -> str:
        observed.append(
            (
                release,
                layout.current_link.resolve(),
                _reloaded_labels(supervisor),
                any(f":{DEFAULT_PORT}/" in url for url in supervisor.probed),
            )
        )
        return "cannot launch helper"

    result = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _: None,
        supervisor=supervisor,
        run_subprocess=supervisor.run,
        probe_health=supervisor.health,
        probe_url=supervisor.page,
        converge_helper=fail,
    )
    release = (layout.releases_dir / "rel-new").resolve()
    assert observed == [(release, release, [spec.deploy.host_label], True)]
    assert result.status == "active" and layout.current_link.resolve() == release
    assert result.degraded == ("permissions-helper: cannot launch helper",)
    assert spec.deploy.web_label in _reloaded_labels(supervisor)


def test_an_unforced_update_does_not_stop_a_host_whose_state_is_unknown(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec, supervisor = _spec(tmp_path, force=False)
    running = supervisor.host()
    # One query of the supervisor fails; the Host goes on with its turns.
    supervisor.script_status(running.service, ProcessStatus(ServiceState.UNKNOWN))
    result = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=supervisor.run,
        probe_health=supervisor.health,
        probe_url=supervisor.page,
        http_post=supervisor.post,
    )
    assert result.status == "failed"
    assert "whether meiva.host.mini runs is unknown" in result.message
    assert supervisor.hosts() == [running] and supervisor.quiesced == []
    assert layout.current_link.resolve() == layout.releases_dir / "rel-prev"


def test_a_harness_that_cannot_be_selected_keeps_the_rollback_target(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec, supervisor = _spec(tmp_path)
    harness = tmp_path / "data" / "harness"
    (harness / "releases" / spec.commit_sha).mkdir(parents=True)
    # A directory where the link belongs cannot be replaced by it.
    (harness / "current" / "bin").mkdir(parents=True)
    result = run_transient_update(
        replace(spec, harness_release=harness / "releases" / spec.commit_sha),
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        supervisor=supervisor,
        run_subprocess=supervisor.run,
        probe_health=supervisor.health,
        probe_url=supervisor.page,
    )
    assert result.status == "failed"
    assert layout.current_link.resolve() == layout.releases_dir / "rel-prev"
    assert layout.previous_link.resolve() == layout.releases_dir / "rel-old"


def test_prune_superseded_removes_a_linked_release_without_its_target(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    linked = layout.releases_dir / "rel-linked"
    linked.symlink_to(elsewhere)
    os.utime(linked, (1, 1), follow_symlinks=False)
    summary = deploy_prune.prune_superseded(1, layout, protected_releases={"rel-new"})
    assert summary["releases"] == ["rel-linked"]
    assert not linked.is_symlink() and elsewhere.is_dir()
    assert set(summary["shared_pools"]) == {"node_modules/orphan", "rust-builds/orphan-rust"}
