from __future__ import annotations

import gzip
import io
import json
import logging
import re
import tarfile
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from pydantic import TypeAdapter

from base.native_process.loaded_commit import RELEASE_RECORD
from services.agent_runner.host_deploy import deploy_prune, deploy_timings
from services.agent_runner.host_deploy.config import LocalDeployConfig
from services.agent_runner.host_deploy.contracts import ActivateSpec, DeployResult, HostLayout
from services.agent_runner.host_deploy.deploy_inputs import (
    backend_lock_digest,
    read_input_marker,
    tree_digest,
    write_input_marker,
)
from services.agent_runner.host_deploy.deploy_timings import (
    StageRecorder,
    configure_deploy_logging,
    emit_stage_telemetry,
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
from services.agent_runner.host_deploy.peer_client import (
    append_release_record_to_tar_gz,
    gzip_tar_bytes,
    stage_release_artifacts,
)
from services.agent_runner.host_deploy.plist import deploy_plist_label
from services.agent_runner.host_deploy.staging import prepare_peer_release
from services.agent_runner.host_deploy.updater import run_transient_update
from services.agent_runner.host_deploy.wire import ReleaseAnnouncement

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
        telemetry=lambda _rid, _rec: None,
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


def test_telemetry_emission_is_fail_open(tmp_path: Path) -> None:
    broken: dict[str, object] = {
        "leg": "prepare"
    }  # missing keys -> the emitter must swallow the KeyError
    emit_stage_telemetry("rel-x", broken)
    rec = StageRecorder(
        release_id="rel-x",
        leg="prepare",
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        status_path=tmp_path / "rel-x.json",
    )
    with rec.stage("extract"):
        pass  # default sink: no SDK collector configured -> no error, no hang
    assert deploy_timings.install_otlp_exporter_if_configured({})() is None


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


def _raw_tar(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, content in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _members(gz_bytes: bytes) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(gz_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            handle = tf.extractfile(member)
            out[member.name] = b"" if handle is None else handle.read()
    return out


def test_release_record_append_copies_existing_members_byte_for_byte() -> None:
    big = bytes(range(256)) * 4096
    raw = _raw_tar({"a/big.bin": big, "b.txt": b"x" * 700, "pyproject.toml": b"[project]\n"})
    gz = append_release_record_to_tar_gz(
        raw, commit_sha=_COMMIT, code_version=7, committed_at="2026-12-16T00:00:00+00:00"
    )
    # Members are spliced, not re-encoded: the original headers and bodies survive unchanged.
    content_end = -(-len(raw.rstrip(b"\0")) // 512) * 512
    plain = gzip.decompress(gz)
    assert plain[:content_end] == raw[:content_end]
    assert plain.endswith(bytes(1024))

    members = _members(gz)
    assert members["a/big.bin"] == big
    assert members["b.txt"] == b"x" * 700
    record = _OBJ.validate_json(members[RELEASE_RECORD])
    assert record["commit"] == _COMMIT and record["code_version"] == 7
    again = append_release_record_to_tar_gz(
        raw, commit_sha=_COMMIT, code_version=7, committed_at="2026-12-16T00:00:00+00:00"
    )
    assert again == gz  # mtime=0 keeps the compressed bytes deterministic


def test_release_record_append_keeps_existing_record_and_accepts_gzip_input() -> None:
    existing = b'{"commit":"keep"}'
    raw = _raw_tar({"./" + RELEASE_RECORD: existing, "x": b"1"})
    gz = append_release_record_to_tar_gz(
        raw, commit_sha=_COMMIT, code_version=1, committed_at="2026-12-16T00:00:00+00:00"
    )
    with tarfile.open(fileobj=io.BytesIO(gz), mode="r:gz") as tf:
        names = [m.name for m in tf.getmembers()]
    assert names.count("./" + RELEASE_RECORD) == 1 and RELEASE_RECORD not in names

    from_gz = append_release_record_to_tar_gz(
        gzip.compress(_raw_tar({"x": b"1"})),
        commit_sha=_COMMIT,
        code_version=1,
        committed_at="2026-12-16T00:00:00+00:00",
    )
    assert set(_members(from_gz)) == {"x", RELEASE_RECORD}
    assert _members(gzip_tar_bytes(_raw_tar({"y": b"2"}))) == {"y": b"2"}
    with pytest.raises(ValueError, match="invalid tar header"):
        _ = append_release_record_to_tar_gz(
            b"not a tar archive" * 64,
            commit_sha=_COMMIT,
            code_version=1,
            committed_at="2026-12-16T00:00:00+00:00",
        )


def test_stage_release_artifacts_records_archive_stage_and_sizes(tmp_path: Path) -> None:
    rec = _recorder(tmp_path, leg="controller")

    def builder(_repo: Path, _sha: str, sub: str | None) -> bytes:
        return _raw_tar({"ui/web/package.json": b"{}"} if sub else {"pyproject.toml": b"x"})

    artifacts = stage_release_artifacts(
        artifacts_root=tmp_path / "artifacts",
        release_id="rel-x",
        commit_sha=_COMMIT,
        repo_path=tmp_path,
        components=("backend", "web"),
        archive_builder=builder,
        clock=lambda: _NOW,
        recorder=rec,
    )
    (stage,) = rec.stages()
    assert stage["name"] == "archive_stage"
    meta = TypeAdapter(dict[str, int]).validate_python(stage["meta"])
    assert meta["backend_bytes"] == artifacts["backend"].num_bytes
    assert meta["web_bytes"] == artifacts["web"].num_bytes
    assert RELEASE_RECORD in _members(artifacts["backend"].path.read_bytes())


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


# --- prepare: parallel legs and unchanged-web reuse ------------------------------------------


def _bundles(package_json: bytes = b'{"name":"meiva-frontend"}\n') -> tuple[bytes, bytes]:
    def targz(entries: dict[str, bytes]) -> bytes:
        return gzip.compress(_raw_tar(entries), mtime=0)

    backend = targz(
        {
            "services/agent_runner/agent_host/invocation/host_runtime/__init__.py": b"",
            "pyproject.toml": b"[project]\nname='meiva'\n",
            "uv.lock": b"lock\n",
        }
    )
    web = targz({"ui/web/package.json": package_json, "ui/web/src/page.tsx": b"export {}\n"})
    return backend, web


def _announcement(rel_id: str, backend_tar: bytes, web_tar: bytes) -> ReleaseAnnouncement:
    import hashlib

    return ReleaseAnnouncement(
        cluster="c",
        release_id=rel_id,
        commit_sha=_COMMIT,
        backend_tar_sha256=hashlib.sha256(backend_tar).hexdigest(),
        backend_tar_bytes=len(backend_tar),
        web_tar_sha256=hashlib.sha256(web_tar).hexdigest(),
        web_tar_bytes=len(web_tar),
        components=("backend", "web"),
        source_node="air",
        issued_at_ms=int(_NOW.timestamp() * 1000),
        expires_at_ms=int(_NOW.timestamp() * 1000) + 60_000,
        nonce="nonce-0123456789",
    )


class _Prepare:
    def __init__(self, tmp_path: Path) -> None:
        self.host = tmp_path / "host"
        self.user = tmp_path / "user"
        self.host.mkdir()
        self.user.mkdir()
        self.cfg_path = self.host / "node.json"
        _ = self.cfg_path.write_text('{"node":"mini"}', encoding="utf-8")
        self.layout = HostLayout(self.host)
        self.cfg = LocalDeployConfig(
            python_bin=Path("/opt/homebrew/bin/python3.12"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            node_bin=Path("/opt/homebrew/bin/node"),
            pnpm_bin=Path("/opt/homebrew/bin/pnpm"),
            host_label="io.meiva.host.mini",
            web_label="io.meiva.web.mini",
        )
        self.commands: list[list[str]] = []
        self.barrier: threading.Barrier | None = None

    def run(
        self, args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        del cwd
        self.commands.append(list(args))
        is_uv = args[0].endswith("/uv")
        is_install = args[0].endswith("/pnpm") and "install" in args
        if self.barrier is not None and (is_uv or is_install):
            _ = self.barrier.wait(timeout=5.0)  # raises if the two legs are not concurrent
        if is_uv:
            py = Path(args[2]) / ".venv" / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            _ = py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            py.chmod(0o755)
        elif args[0].endswith("/pnpm") and "build" in args:
            web_dir = Path(args[2])
            (web_dir / ".next").mkdir(parents=True, exist_ok=True)
            _ = (web_dir / ".next" / "BUILD_ID").write_text("b1\n", encoding="utf-8")
            nxt = web_dir / "node_modules" / "next" / "dist" / "bin" / "next"
            nxt.parent.mkdir(parents=True, exist_ok=True)
            _ = nxt.write_text("#!/bin/sh\n", encoding="utf-8")
        return 0, ""

    async def prepare(
        self, rel_id: str, backend: bytes, web: bytes, *, force_rebuild: bool = False
    ) -> dict[str, object]:
        async def fetch(component: str, dest: Path) -> None:
            _ = dest.write_bytes(backend if component == "backend" else web)

        _ = await prepare_peer_release(
            layout=self.layout,
            config_path=self.cfg_path,
            user_home=self.user,
            deploy_cfg=self.cfg,
            announcement=_announcement(rel_id, backend, web),
            fetch_bundle=fetch,
            clock=lambda: _NOW,
            run_subprocess=self.run,
            disk_free_bytes=lambda _p: 10 * 1024**3,
            force_rebuild=force_rebuild,
        )
        doc = read_deploy_status(self.layout.deploy_runs_dir / f"{rel_id}.json")
        assert doc is not None
        return doc


async def test_prepare_runs_backend_and_web_legs_concurrently(tmp_path: Path) -> None:
    env = _Prepare(tmp_path)
    env.barrier = threading.Barrier(2)  # uv sync and pnpm install must be in flight together
    backend, web = _bundles()
    doc = await env.prepare("rel-aaaaaaaaaa", backend, web)
    assert doc["status"] == "staged"
    assert (env.layout.releases_dir / "rel-aaaaaaaaaa" / ".venv").is_symlink()
    assert (env.layout.web_releases_dir / "rel-aaaaaaaaaa" / ".next" / "BUILD_ID").is_file()


async def _primed(tmp_path: Path) -> tuple[_Prepare, bytes, bytes]:
    """A host whose active web release was built from the sample bundle."""
    env = _Prepare(tmp_path)
    backend, web = _bundles()
    first = await env.prepare("rel-1111111111", backend, web)
    assert first["web_unchanged"] is False
    atomic_symlink(env.layout.web_current_link, env.layout.web_releases_dir / "rel-1111111111")
    assert read_input_marker(env.layout.web_releases_dir / "rel-1111111111")["web_build"]
    env.commands.clear()
    return env, backend, web


async def test_prepare_reuses_active_web_when_inputs_unchanged(tmp_path: Path) -> None:
    env, backend, web = await _primed(tmp_path)
    second = await env.prepare("rel-2222222222", backend, web)
    assert second["web_unchanged"] is True
    assert second["cache_hits"] == ["web"] and second["skipped_components"] == ["web"]
    assert not any(c[0].endswith("/pnpm") for c in env.commands)  # no install, no build
    assert any(c[0].endswith("/uv") for c in env.commands)  # backend is still built
    assert not (env.layout.web_releases_dir / "rel-2222222222").exists()
    assert (env.layout.releases_dir / "rel-2222222222" / ".venv").is_symlink()
    web_validate = next(s for s in _stages_of(second) if s["name"] == "web_validate")
    assert web_validate["status"] == "skipped"
    assert TypeAdapter(dict[str, object]).validate_python(web_validate["meta"])["cache_hit"] is True


async def test_force_rebuild_ignores_the_web_cache(tmp_path: Path) -> None:
    env, backend, web = await _primed(tmp_path)
    forced = await env.prepare("rel-3333333333", backend, web, force_rebuild=True)
    assert forced["web_unchanged"] is False
    assert any(c[0].endswith("/pnpm") and "build" in c for c in env.commands)


async def test_changed_web_inputs_rebuild(tmp_path: Path) -> None:
    env, backend, _web = await _primed(tmp_path)
    _, changed_web = _bundles(b'{"name":"changed"}\n')
    changed = await env.prepare("rel-4444444444", backend, changed_web)
    assert changed["web_unchanged"] is False
    assert any(c[0].endswith("/pnpm") and "install" in c for c in env.commands)


async def test_prepare_failure_in_one_leg_waits_for_the_other_and_keeps_timings(
    tmp_path: Path,
) -> None:
    env = _Prepare(tmp_path)
    backend, web = _bundles()
    real_run = env.run

    def failing(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if args[0].endswith("/uv"):
            return 2, "resolution failed"
        return real_run(args, _env, cwd=cwd)

    env.run = failing  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="uv sync failed"):
        _ = await env.prepare("rel-5555555555", backend, web)
    assert not (env.layout.deploy_staging_dir / "rel-5555555555").exists()
    doc = read_deploy_status(env.layout.deploy_runs_dir / "rel-5555555555.json")
    assert doc is not None
    failed = [s for s in _stages_of(doc) if s["status"] == "failed"]
    assert [s["name"] for s in failed] == ["uv_sync"]


# --- activate: post-active prune, concurrent legs, unchanged web -----------------------------


def _seed_release(layout: HostLayout, rel: str, commit: str, *, web: bool = True) -> None:
    src = layout.releases_dir / rel / "source"
    (src / "services" / "agent_runner" / "agent_host" / "invocation" / "host_runtime").mkdir(
        parents=True
    )
    _ = (src / RELEASE_RECORD).write_text(
        json.dumps({"commit": commit, "code_version": 1, "committed_at": "2026-12-16T00:00:00Z"}),
        encoding="utf-8",
    )
    py = src / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    _ = py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (layout.releases_dir / rel / ".venv").symlink_to(Path("source") / ".venv")
    if web:
        wdir = layout.web_releases_dir / rel
        (wdir / ".next").mkdir(parents=True)
        _ = (wdir / ".next" / "BUILD_ID").write_text("b\n", encoding="utf-8")
        nxt = wdir / "node_modules" / "next" / "dist" / "bin" / "next"
        nxt.parent.mkdir(parents=True)
        _ = nxt.write_text("#!/bin/sh\n", encoding="utf-8")


def _spec(
    tmp_path: Path,
    *,
    components: tuple[Literal["backend", "web"], ...],
    web_unchanged: bool = False,
) -> ActivateSpec:
    home = tmp_path / "host"
    plist = tmp_path / "user" / "Library" / "LaunchAgents" / "deploy.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    _ = plist.write_bytes(b"<plist/>")
    cfg = home / "node.json"
    _ = cfg.write_text('{"node":"mini"}', encoding="utf-8")
    return ActivateSpec(
        release_id="rel-new",
        commit_sha="n" * 40,
        components=components,
        host_home=str(home),
        config_path=str(cfg),
        user_home=str(tmp_path / "user"),
        uid=501,
        port=18281,
        browser_port=8280,
        web_port=8290,
        host_label="io.meiva.host.mini",
        web_label="io.meiva.web.mini",
        deploy_label=deploy_plist_label("mini", "rel-new"),
        plist_path=str(plist),
        keep_releases=1,
        force=True,
        darwin=False,
        web_unchanged=web_unchanged,
    )


def _activate_env(tmp_path: Path) -> HostLayout:
    layout = HostLayout(tmp_path / "host")
    for rel in ("rel-old", "rel-prev", "rel-new"):
        _seed_release(layout, rel, "n" * 40 if rel == "rel-new" else "o" * 40)
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-prev")
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-old")
    atomic_symlink(layout.web_current_link, layout.web_releases_dir / "rel-prev")
    atomic_symlink(layout.web_previous_link, layout.web_releases_dir / "rel-old")
    return layout


def _not_running_run(calls: list[list[str]]):
    def run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        del cwd
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            return 0, "\tstate = not running\n"
        return 0, ""

    return run


def test_status_is_active_before_prune_runs_and_prune_is_recorded_async(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path, components=("backend", "web"))
    status_path = layout.deploy_runs_dir / "rel-new.json"
    observed: dict[str, object] = {}

    def spying(s: ActivateSpec, lay: HostLayout) -> dict[str, list[str]]:
        doc = read_deploy_status(status_path)
        assert doc is not None
        observed["status_at_prune_start"] = doc["status"]
        observed["pending"] = doc["prune_pending"]
        observed["stage_names"] = {x["name"] for x in _stages_of(doc)}
        return deploy_prune.prune_superseded(s, lay)

    calls: list[list[str]] = []
    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=_not_running_run(calls),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
        prune=spying,
    )
    assert res.status == "active"
    # The controller-visible terminal status landed before any prune work began.
    assert observed["status_at_prune_start"] == "active"
    assert observed["pending"] is True
    assert {"backup", "bootstrap", "healthz", "web_activate", "web_bootstrap"} <= set(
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
    events = deploy_timings.events_path_for(status_path).read_text()
    assert '"name": "prune"' in events


def test_prune_failure_never_changes_the_active_outcome(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path, components=("backend", "web"))

    def explode(_s: ActivateSpec, _l: HostLayout) -> dict[str, list[str]]:
        raise OSError("disk gone")

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=_not_running_run([]),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
        prune=explode,
    )
    assert res.status == "active"
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None and doc["status"] == "active"
    assert TypeAdapter(dict[str, object]).validate_python(doc["prune"])["status"] == "failed"


def test_backend_and_web_activation_legs_overlap(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path, components=("backend", "web"))
    barrier = threading.Barrier(2)

    def run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        del cwd
        if args[:2] == ["launchctl", "print"]:
            return 0, "\tstate = not running\n"
        if args[:2] == ["launchctl", "kickstart"]:
            _ = barrier.wait(timeout=5.0)  # both services restart at the same moment or fail
        return 0, ""

    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=run,
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
    )
    assert res.status == "active"
    assert layout.web_current_link.resolve() == (layout.web_releases_dir / "rel-new").resolve()


def test_unchanged_web_is_not_bounced_and_links_stay_put(tmp_path: Path) -> None:
    layout = _activate_env(tmp_path)
    spec = _spec(tmp_path, components=("backend", "web"), web_unchanged=True)
    # Unchanged web was never staged under the new release id.
    import shutil

    shutil.rmtree(layout.web_releases_dir / "rel-new")
    calls: list[list[str]] = []
    res = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=_not_running_run(calls),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: True,
    )
    assert res.status == "active"
    assert not any("io.meiva.web.mini" in " ".join(c) for c in calls if c[0] == "launchctl")
    assert layout.web_current_link.resolve() == (layout.web_releases_dir / "rel-prev").resolve()
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    web_doc = TypeAdapter(dict[str, object]).validate_python(doc["web"])
    assert web_doc["skipped_unchanged"] is True and web_doc["status"] == "active"
    web_stage = next(s for s in _stages_of(doc) if s["name"] == "web_activate")
    assert TypeAdapter(dict[str, object]).validate_python(web_stage["meta"]) == {
        "skipped_unchanged": True
    }

    # An unchanged-but-unhealthy web service is restarted in place, links still untouched.
    calls.clear()
    health = iter([False, True])
    unhealthy = run_transient_update(
        _spec(tmp_path, components=("web",), web_unchanged=True),
        clock=lambda: _NOW,
        monotonic=_Ticker(),
        sleep=lambda _s: None,
        run_subprocess=_not_running_run(calls),
        probe_health=lambda _u, _t: (True, "n" * 40),
        probe_url=lambda _u, _t: next(health),
    )
    assert unhealthy.status == "active"
    assert any(c[:2] == ["launchctl", "kickstart"] for c in calls)
    assert layout.web_current_link.resolve() == (layout.web_releases_dir / "rel-prev").resolve()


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
