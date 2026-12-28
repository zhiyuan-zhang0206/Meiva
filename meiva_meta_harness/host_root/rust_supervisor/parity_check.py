"""Check compiled `meiva-host-root` over HTTP against the canonical Pydantic wire contract.

The checks exercise all five routes through `RootControlClient` and inspect raw HTTP
responses for wire details the client normalizes.

Run explicitly where `cargo` is installed (developer machines and Rust CI):

    .venv/bin/python meiva_meta_harness/host_root/rust_supervisor/parity_check.py

It is intentionally kept outside `tests/` so Python-only CI does not add a `skipif` site to the
frozen `scripts/structure/skip_sites.py` budget or report an unexecuted test as passed.
"""

from __future__ import annotations

import io
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import httpx
from pydantic import TypeAdapter

from base.api_contracts.host.root import (
    ROOT_ACTIVATE_PATH,
    ROOT_RELEASE_ID_HEADER,
    ROOT_RELEASE_SHA_HEADER,
    ROOT_STAGE_PATH,
    ROOT_START_PATH,
    ROOT_STATUS_PATH,
    ROOT_STOP_PATH,
    RootActivateReply,
    RootActivateRequest,
    RootErrorReply,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootStageReply,
    RootStatusReply,
)
from base.host.system.launchd import render_unit_plist
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host_deploy import (
    LEGACY_PACKAGE,
    RENAMED_PACKAGE,
    HostLayout,
    atomic_symlink,
)
from meiva_meta_harness.host_root.bridges import (
    bridge_releases_dir,
)
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.targets import RootTarget

_JSON_OBJECT = TypeAdapter(dict[str, object])
_CRATE_DIR = Path(__file__).resolve().parent
_RELEASE_BIN = _CRATE_DIR / "target" / "release" / "meiva-host-root"
_SHA_A = "a" * 40
_SHA_B = "b" * 40
_REL_A = f"rel-{_SHA_A[:10]}"
_REL_B = f"rel-{_SHA_B[:10]}"
_TOKEN = "parity-test-bearer-token-0123456789"  # noqa: S105
_NODE = "demo"
_HOST_LABEL = "meiva.host.demo"
_WEB_LABEL = "meiva.web.demo"
_BRIDGE_LABEL = "meiva.bridge.sample"
_HELPER_PREFIX = (
    "/test/MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper",
    "--run",
    "--",
)
_REMOVED_HEALTH_PATH = "/root/v1/health"
_REMOVED_ROLLBACK_PATH = "/root/v1/rollback"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        _, port = TypeAdapter(tuple[str, int]).validate_python(sock.getsockname())
        return port


def _ensure_release_binary() -> Path:
    if _RELEASE_BIN.is_file():
        return _RELEASE_BIN
    if shutil.which("cargo") is None:
        raise RuntimeError("cargo is required to build meiva-host-root for parity verification")
    _ = subprocess.run(
        ["cargo", "build", "--release"],
        cwd=_CRATE_DIR,
        check=True,
        capture_output=True,
        text=True,
    )
    if not _RELEASE_BIN.is_file():
        raise RuntimeError(f"expected release binary at {_RELEASE_BIN}")
    return _RELEASE_BIN


def _write_archive(path: Path, sha: str, *, traversal: bool = False) -> Path:
    buf = io.BytesIO()
    record = (
        ReleaseRecord(commit=sha, code_version=1, committed_at="2026-12-25T08:00:00+00:00")
        .to_json()
        .encode("utf-8")
    )
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        if traversal:
            info = tarfile.TarInfo("../escape.txt")
            data = b"boom"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        else:
            for name, content in ((RELEASE_RECORD, record), ("pyproject.toml", b"[project]\n")):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
    _ = path.write_bytes(buf.getvalue())
    return path


def _write_plist(agents_dir: Path, label: str, args: list[str]) -> None:
    path = agents_dir / f"{label}.plist"
    raw = render_unit_plist(
        label=label,
        program_arguments=args,
        working_directory=agents_dir,
        stdout_path=agents_dir / f"{label}.out.log",
        stderr_path=agents_dir / f"{label}.err.log",
        environment={"HOME": str(agents_dir.parent)},
        lifecycle={"KeepAlive": True, "RunAtLoad": True},
    )
    _ = path.write_bytes(raw)
    path.chmod(0o600)


def _setup_temp_home(tmp_path: Path) -> tuple[Path, Path, Path, Path, HostLayout]:
    user_home = (tmp_path / "user").resolve()
    host_home = (tmp_path / "host").resolve()
    meiva_home = user_home / ".meiva"
    agents_dir = user_home / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True)
    host_home.mkdir(parents=True)
    meiva_home.mkdir(parents=True)

    token_file = host_home / "meiva.token"
    _ = token_file.write_text(_TOKEN + "\n", encoding="utf-8")
    token_file.chmod(0o600)

    host_json: dict[str, object] = {
        "node": _NODE,
        "cluster": "test",
        "deploy": {
            "python_bin": "/opt/toolchain/bin/interpreter",
            "uv_bin": "/opt/toolchain/bin/uv",
            "host_label": _HOST_LABEL,
            "web_label": _WEB_LABEL,
            "min_free_mb": 128,
            "host": {"browser_session_db": str(host_home / "state" / "sessions.sqlite3")},
        },
    }
    _ = (host_home / "host.json").write_text(json.dumps(host_json), encoding="utf-8")

    layout = HostLayout(host_home)
    rel_a = layout.releases_dir / _REL_A
    rel_a.mkdir(parents=True)
    _ = (rel_a / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=_SHA_A, code_version=1, committed_at="2026-12-25T08:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )
    atomic_symlink(layout.current_link, rel_a)

    _write_plist(
        agents_dir,
        _HOST_LABEL,
        [
            *_HELPER_PREFIX,
            "/opt/toolchain/bin/interpreter",
            str(host_home / "bin" / "node_entry.py"),
            "--home",
            str(host_home),
        ],
    )
    _write_plist(
        agents_dir,
        _WEB_LABEL,
        [
            *_HELPER_PREFIX,
            "/opt/toolchain/bin/interpreter",
            str(host_home / "bin" / "web_entry.py"),
            "--home",
            str(host_home),
            "--port",
            "8290",
        ],
    )
    _write_plist(
        agents_dir,
        _BRIDGE_LABEL,
        [
            *_HELPER_PREFIX,
            "/old/bridge/bin/interpreter",
            "-m",
            f"{LEGACY_PACKAGE}.external_bridge",
            "--unit",
            "1",
        ],
    )
    return user_home, host_home, meiva_home, agents_dir, layout


def _require(message: str, *, ok: bool) -> None:
    if not ok:
        raise AssertionError(message)


@contextmanager
def _run_daemon(
    binary: Path,
    *,
    user_home: Path,
    host_home: Path,
    agents_dir: Path,
    port: int,
    supervisor: str = "fake",
    stage_command: Path | None = None,
) -> Generator[tuple[str, subprocess.Popen[str]]]:
    cmd = [
        str(binary),
        "--host-home",
        str(host_home),
        "--user-home",
        str(user_home),
        "--agents-dir",
        str(agents_dir),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--supervisor",
        supervisor,
    ]
    if stage_command is not None:
        cmd.extend(["--stage-command", str(stage_command)])
    proc = subprocess.Popen(  # noqa: S603
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        ready = False
        for _ in range(100):
            if proc.poll() is not None:
                break
            try:
                resp = httpx.get(
                    f"{base_url}{ROOT_STATUS_PATH}",
                    headers={"Authorization": f"Bearer {_TOKEN}"},
                    timeout=0.5,
                    trust_env=False,
                )
                if resp.status_code == 200:
                    ready = True
                    break
            except httpx.HTTPError:
                time.sleep(0.05)  # timing-guard: waits for daemon socket bind during setup
        if not ready:
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            raise RuntimeError(
                f"meiva-host-root failed to become ready (rc={proc.poll()}): {stderr}"
            )
        yield base_url, proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                _ = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                _ = proc.wait(timeout=5)


def _check_auth_and_schema(http: httpx.Client, base_url: str, auth: dict[str, str]) -> None:
    unauth = http.get(f"{base_url}{ROOT_STATUS_PATH}")
    _require(f"expected 401 unauth, got {unauth.status_code}", ok=unauth.status_code == 401)
    _require(
        "unexpected unauth error envelope",
        ok=RootErrorReply.model_validate_json(unauth.content).error == "unauthorized",
    )
    bad_tok = http.get(f"{base_url}{ROOT_STATUS_PATH}", headers={"Authorization": "Bearer wrong"})
    _require(f"expected 401 bad token, got {bad_tok.status_code}", ok=bad_tok.status_code == 401)
    _ = RootErrorReply.model_validate_json(bad_tok.content)

    extra = http.post(f"{base_url}{ROOT_STOP_PATH}", headers=auth, json={"unknown": True})
    _require(f"expected 400 unknown field, got {extra.status_code}", ok=extra.status_code == 400)
    _ = RootErrorReply.model_validate_json(extra.content)

    bad_rel = http.post(
        f"{base_url}{ROOT_ACTIVATE_PATH}", headers=auth, json={"release_id": "rel..bad"}
    )
    _require(
        f"expected 400 bad release_id, got {bad_rel.status_code}", ok=bad_rel.status_code == 400
    )
    _ = RootErrorReply.model_validate_json(bad_rel.content)

    # Confirm speculative routes are not exposed; /root/v1/* stays strictly 5 canonical routes.
    removed_health = http.get(f"{base_url}{_REMOVED_HEALTH_PATH}", headers=auth)
    _require("health route should return 404", ok=removed_health.status_code == 404)
    _ = RootErrorReply.model_validate_json(removed_health.content)
    removed_rb = http.post(f"{base_url}{_REMOVED_ROLLBACK_PATH}", headers=auth, json={})
    _require("rollback route should return 404", ok=removed_rb.status_code == 404)
    _ = RootErrorReply.model_validate_json(removed_rb.content)


def _read_deploy_run(layout: HostLayout, release: str) -> dict[str, object]:
    return _JSON_OBJECT.validate_json((layout.deploy_runs_dir / f"{release}.json").read_bytes())


def _check_status_and_lifecycle(
    http: httpx.Client,
    client: RootControlClient,
    target: RootTarget,
    base_url: str,
    auth: dict[str, str],
    layout: HostLayout,
) -> None:
    raw_status = http.get(f"{base_url}{ROOT_STATUS_PATH}", headers=auth)
    _require("status did not return 200", ok=raw_status.status_code == 200)
    _require("empty degraded must be omitted", ok="degraded" not in raw_status.json())
    parsed_status = RootStatusReply.model_validate_json(raw_status.content)
    _require("unexpected current_release", ok=parsed_status.current_release == _REL_A)
    _require("unexpected root_sha", ok=parsed_status.root_sha == _SHA_A)
    _require("unexpected previous_release", ok=parsed_status.previous_release is None)
    _require("expected healthy status", ok=parsed_status.host_healthy and parsed_status.web_healthy)
    _require("RootControlClient status mismatch", ok=client.status(target) == parsed_status)

    raw_stop = http.post(f"{base_url}{ROOT_STOP_PATH}", headers=auth, json={})
    _require("stop did not return 200", ok=raw_stop.status_code == 200)
    _require("empty degraded must be omitted on stop", ok="degraded" not in raw_stop.json())
    stop_reply = RootLifecycleReply.model_validate_json(raw_stop.content)
    _require("unexpected stop reply", ok=stop_reply.ok and stop_reply.action == "stop")
    last_stop = _JSON_OBJECT.validate_json((layout.deploy_runs_dir / "last-stop.json").read_bytes())
    _require(
        "last-stop.json previous_release mismatch",
        ok=last_stop["previous_release"] == _REL_A,
    )

    _check_start(http, client, target, base_url, auth, layout)


def _check_start(
    http: httpx.Client,
    client: RootControlClient,
    target: RootTarget,
    base_url: str,
    auth: dict[str, str],
    layout: HostLayout,
) -> None:
    raw_start = http.post(
        f"{base_url}{ROOT_START_PATH}",
        headers=auth,
        json=RootLifecycleRequest().model_dump(mode="json"),
    )
    _require("start did not return 200", ok=raw_start.status_code == 200)
    start_reply = RootLifecycleReply.model_validate_json(raw_start.content)
    _require("unexpected start reply", ok=start_reply.ok and start_reply.action == "start")
    _require(
        "last-stop.json should be deleted after start",
        ok=not (layout.deploy_runs_dir / "last-stop.json").exists(),
    )
    _require(
        "last-start.json should be written after start",
        ok=(layout.deploy_runs_dir / "last-start.json").is_file(),
    )
    _require("idempotent second start failed", ok=client.start(target, RootLifecycleRequest()).ok)
    _require("RootControlClient stop failed", ok=client.stop(target, RootLifecycleRequest()).ok)
    _require("RootControlClient restart failed", ok=client.start(target, RootLifecycleRequest()).ok)


def _check_stage_activate_rollback(
    binary: Path,
    tmp_path: Path,
    http: httpx.Client,
    client: RootControlClient,
    target: RootTarget,
    base_url: str,
    auth: dict[str, str],
    user_home: Path,
    host_home: Path,
    meiva_home: Path,
    agents_dir: Path,
    layout: HostLayout,
    proc: subprocess.Popen[str],
) -> None:
    evil_archive = _write_archive(tmp_path / "evil.tar.gz", _SHA_B, traversal=True)
    evil_resp = http.post(
        f"{base_url}{ROOT_STAGE_PATH}",
        headers={**auth, ROOT_RELEASE_ID_HEADER: _REL_B, ROOT_RELEASE_SHA_HEADER: _SHA_B},
        content=evil_archive.read_bytes(),
    )
    _require("traversal archive should return 400", ok=evil_resp.status_code == 400)
    _require(
        "evil stage must fail", ok=not RootStageReply.model_validate_json(evil_resp.content).ok
    )

    good_archive = _write_archive(tmp_path / "good.tar.gz", _SHA_B)
    stage_reply = client.stage(target, good_archive, release_sha=_SHA_B, release_id=_REL_B)
    _require("stage failed", ok=stage_reply.ok and stage_reply.release_id == _REL_B)
    _require("staged_bridges mismatch", ok=stage_reply.staged_bridges == (_BRIDGE_LABEL,))
    stage_doc = _read_deploy_run(layout, _REL_B)
    stage_timings = _JSON_OBJECT.validate_python(stage_doc["stage_timings"])
    _require("missing extract_s", ok="extract_s" in stage_timings)

    miss = http.post(
        f"{base_url}{ROOT_ACTIVATE_PATH}", headers=auth, json={"release_id": "rel-missing"}
    )
    _require("missing release activate should return 500", ok=miss.status_code == 500)
    _require("missing must fail", ok=not RootActivateReply.model_validate_json(miss.content).ok)

    _check_activate_and_rollback(
        binary,
        client,
        target,
        user_home,
        host_home,
        meiva_home,
        agents_dir,
        layout,
        proc,
    )


def _check_activate_and_rollback(
    binary: Path,
    client: RootControlClient,
    target: RootTarget,
    user_home: Path,
    host_home: Path,
    meiva_home: Path,
    agents_dir: Path,
    layout: HostLayout,
    proc: subprocess.Popen[str],
) -> None:
    bridge_py = meiva_home / "bridge" / "releases" / _REL_B / ".venv" / "bin" / "python"
    bridge_py.parent.mkdir(parents=True, exist_ok=True)
    _ = bridge_py.write_text("#!/bin/sh\n", encoding="utf-8")
    bridge_py.chmod(0o755)
    # The staged release has the new package name, so the retargeted plist must name its module.
    renamed = bridge_py.parents[1] / "lib" / "python3.12" / "site-packages" / RENAMED_PACKAGE
    renamed.mkdir(parents=True)
    bridge_path = agents_dir / f"{_BRIDGE_LABEL}.plist"
    plist_fields = TypeAdapter(dict[str, object])
    before = plist_fields.validate_python(plistlib.loads(bridge_path.read_bytes()))

    act_reply = client.activate(target, RootActivateRequest(release_id=_REL_B))
    _require("activate failed", ok=act_reply.ok and act_reply.current_release == _REL_B)
    _require("previous_release mismatch after activate", ok=act_reply.previous_release == _REL_A)
    _require("bridge restart mismatch", ok=act_reply.restarted_bridges == (_BRIDGE_LABEL,))
    after = plist_fields.validate_python(plistlib.loads(bridge_path.read_bytes()))
    _require(
        "bridge plist not retargeted",
        ok=after.pop("ProgramArguments")
        == [
            *_HELPER_PREFIX,
            str(bridge_py),
            "-m",
            f"{RENAMED_PACKAGE}.external_bridge",
            "--unit",
            "1",
        ],
    )
    _ = before.pop("ProgramArguments")
    _require("bridge plist fields changed during retargeting", ok=after == before)
    run_doc = _read_deploy_run(layout, _REL_B)
    _require("deploy run not active", ok=run_doc.get("status") == "active")

    # Activating a different commit must trigger graceful self-exit (rc=0) after replying.
    _require("daemon did not exit 0 after new-commit activate", ok=proc.wait(timeout=5) == 0)

    # Simulate launchd/systemd restarting the supervisor under the newly activated `current`.
    port_b = _free_port()
    with (
        _run_daemon(
            binary,
            user_home=user_home,
            host_home=host_home,
            agents_dir=agents_dir,
            port=port_b,
        ) as (base_url_b, proc_b),
        httpx.Client(trust_env=False, timeout=10.0) as http_b,
        RootControlClient(client=http_b) as client_b,
    ):
        target_b = RootTarget(
            node=_NODE, base_url=base_url_b, token=_TOKEN, root_port=port_b, is_local=True
        )
        _require("restarted root_sha mismatch", ok=client_b.status(target_b).root_sha == _SHA_B)
        rb_reply = client_b.activate(
            target_b, RootActivateRequest(release_id=_REL_A, include_bridges=False, force=True)
        )
        _require(
            "explicit activate revert symlink swap mismatch",
            ok=rb_reply.ok
            and rb_reply.current_release == _REL_A
            and rb_reply.previous_release == _REL_B,
        )
        _require("daemon did not exit 0 after revert activate", ok=proc_b.wait(timeout=5) == 0)


def _extract_python_stage_entrypoint() -> str:
    source = (_CRATE_DIR / "src" / "stage_builder.rs").read_text(encoding="utf-8")
    match = re.search(
        r'const PYTHON_STAGE_ENTRYPOINT: &str = "\\\n(.*?)";',
        source,
        flags=re.DOTALL,
    )
    if match is None:
        raise AssertionError("PYTHON_STAGE_ENTRYPOINT not found in stage_builder.rs")
    script = match.group(1).replace("\\\\n", "\\n")
    return script.replace("{package}", LEGACY_PACKAGE)


def _write_online_prune_wrapper(tmp_path: Path) -> Path:
    entrypoint = _extract_python_stage_entrypoint()
    runner = tmp_path / "run_stage_entrypoint.py"
    _ = runner.write_text(
        "\n".join(
            [
                "import sys",
                "from pathlib import Path",
                "import meiva_meta_harness.host_root.staging as staging",
                "from meiva_meta_harness.host_deploy import HostLayout",
                "from meiva_meta_harness.host_root.bridges import bridge_releases_dir",
                "from base.native_process.loaded_commit import RELEASE_RECORD",
                "from base.paths import harness_root",
                "def _fake_steps():",
                "    def _h(_src, sha, cfg, _run):",
                "        d = harness_root(cfg.meiva_home) / 'releases' / sha",
                "        d.mkdir(parents=True, exist_ok=True)",
                "        return d",
                "    def _host(src, rel_id, _sha, cfg, _run):",
                "        d = HostLayout(cfg.host_home).releases_dir / rel_id",
                "        d.mkdir(parents=True, exist_ok=True)",
                "        (d / RELEASE_RECORD).write_text((src / RELEASE_RECORD).read_text())",
                "        return d",
                "    def _br(_src, rel_id, _sha, cfg, _run):",
                "        (bridge_releases_dir(cfg.meiva_home) / rel_id).mkdir(parents=True, exist_ok=True)",
                "        return ('meiva.bridge.sample',)",
                "    return staging.StageSteps(",
                "        stage_harness=_h,",
                "        stage_web_pools=lambda _s, _c, _r: None,",
                "        stage_host=_host,",
                "        stage_bridges=_br,",
                "        stage_rust_pools=lambda _s, _c, _r: False,",
                "    )",
                "staging.default_stage_steps = _fake_steps",
                f"exec({entrypoint!r}, {{'__name__': '__main__'}})",
                "",
            ]
        ),
        encoding="utf-8",
    )
    wrapper = tmp_path / "stage_entrypoint.sh"
    _ = wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -I -B "{runner}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def _seed_prune_fixtures(
    host_home: Path, meiva_home: Path, layout: HostLayout
) -> tuple[str, str, str]:
    sha_old = "1" * 40
    sha_prev = "2" * 40
    sha_new = "3" * 40
    cfg_path = host_home / "host.json"
    cfg_raw = TypeAdapter(dict[str, object]).validate_json(cfg_path.read_text(encoding="utf-8"))
    deploy = TypeAdapter(dict[str, object]).validate_python(cfg_raw["deploy"])
    deploy["keep_releases"] = 1
    deploy["node_bin"] = "/opt/toolchain/bin/node"
    deploy["pnpm_bin"] = "/opt/toolchain/bin/pnpm"
    cfg_raw["deploy"] = deploy
    _ = cfg_path.write_text(json.dumps(cfg_raw), encoding="utf-8")

    for name, sha, mtime in (("rel-old", sha_old, 1), ("rel-prev", sha_prev, 2)):
        rel_dir = layout.releases_dir / name
        rel_dir.mkdir(parents=True, exist_ok=True)
        _ = (rel_dir / RELEASE_RECORD).write_text(
            ReleaseRecord(
                commit=sha, code_version=1, committed_at="2026-12-25T08:00:00+00:00"
            ).to_json(),
            encoding="utf-8",
        )
        os.utime(rel_dir, (mtime, mtime))
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-prev")

    bridges_dir = bridge_releases_dir(meiva_home)
    for name, mtime in (("rel-old", 1), ("rel-prev", 2), (_REL_A, 3)):
        entry = bridges_dir / name
        entry.mkdir(parents=True, exist_ok=True)
        os.utime(entry, (mtime, mtime))

    harness_dir = harness_root(meiva_home) / "releases"
    for sha, mtime in ((sha_old, 1), (sha_prev, 2), (_SHA_A, 3)):
        entry = harness_dir / sha
        entry.mkdir(parents=True, exist_ok=True)
        os.utime(entry, (mtime, mtime))

    layout.deploy_staging_dir.mkdir(parents=True, exist_ok=True)
    (layout.deploy_staging_dir / "root-stage-stale").mkdir()
    _ = (layout.deploy_staging_dir / "upload-stale.tar.gz").write_text("stale", encoding="utf-8")
    return sha_old, sha_prev, sha_new


def _check_subprocess_online_prune(binary: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="meiva-root-prune-parity-") as td:
        tmp_path = Path(td)
        user_home, host_home, meiva_home, agents_dir, layout = _setup_temp_home(tmp_path)
        sha_old, sha_prev, sha_new = _seed_prune_fixtures(host_home, meiva_home, layout)
        wrapper = _write_online_prune_wrapper(tmp_path)
        supervisor = "launchd" if sys.platform == "darwin" else "systemd"
        port = _free_port()
        with (
            _run_daemon(
                binary,
                user_home=user_home,
                host_home=host_home,
                agents_dir=agents_dir,
                port=port,
                supervisor=supervisor,
                stage_command=wrapper,
            ) as (base_url, _proc),
            httpx.Client(trust_env=False, timeout=15.0) as http,
            RootControlClient(client=http) as client,
        ):
            target = RootTarget(
                node=_NODE, base_url=base_url, token=_TOKEN, root_port=port, is_local=True
            )
            archive = _write_archive(tmp_path / "new.tar.gz", sha_new)
            rel_new = f"rel-{sha_new[:10]}"
            reply = client.stage(target, archive, release_sha=sha_new, release_id=rel_new)
            _require("subprocess stage failed", ok=reply.ok and reply.release_id == rel_new)
            _require(
                "subprocess staged_bridges mismatch",
                ok=reply.staged_bridges == (_BRIDGE_LABEL,),
            )
            doc = _read_deploy_run(layout, rel_new)
            _require("prune_pending must be False", ok=doc.get("prune_pending") is False)
            prune = TypeAdapter(dict[str, object]).validate_python(doc.get("prune"))
            _require("prune status not ok", ok=prune.get("status") == "ok")
            removed = TypeAdapter(dict[str, list[str]]).validate_python(prune.get("removed"))
            _require("rel-old not pruned", ok=removed.get("releases") == ["rel-old"])
            _require("bridge rel-old not pruned", ok=removed.get("bridges") == ["rel-old"])
            _require("harness sha_old not pruned", ok=removed.get("harness") == [sha_old])
            _require(
                "stale staging not pruned",
                ok=set(removed.get("staging", [])) == {"root-stage-stale", "upload-stale.tar.gz"},
            )
            timings = _JSON_OBJECT.validate_python(doc["stage_timings"])
            _require("missing prune_s", ok="prune_s" in timings)
            _require("rel-old still exists", ok=not (layout.releases_dir / "rel-old").exists())
            _require("rel-prev was pruned", ok=(layout.releases_dir / "rel-prev").is_dir())
            _require("current release was pruned", ok=(layout.releases_dir / _REL_A).is_dir())
            _require("new release was pruned", ok=(layout.releases_dir / rel_new).is_dir())
            _require(
                "harness sha_prev was pruned",
                ok=(harness_root(meiva_home) / "releases" / sha_prev).is_dir(),
            )
            _require(
                "root-stage dir left behind",
                ok=not (layout.deploy_staging_dir / f"root-stage-{rel_new}").exists(),
            )


def main() -> int:
    binary = _ensure_release_binary()
    auth = {"Authorization": f"Bearer {_TOKEN}"}
    with tempfile.TemporaryDirectory(prefix="meiva-root-parity-") as td:
        tmp_path = Path(td)
        user_home, host_home, meiva_home, agents_dir, layout = _setup_temp_home(tmp_path)
        port = _free_port()
        with (
            _run_daemon(
                binary,
                user_home=user_home,
                host_home=host_home,
                agents_dir=agents_dir,
                port=port,
            ) as (base_url, proc),
            httpx.Client(trust_env=False, timeout=10.0) as http,
            RootControlClient(client=http) as client,
        ):
            target = RootTarget(
                node=_NODE, base_url=base_url, token=_TOKEN, root_port=port, is_local=True
            )
            _check_auth_and_schema(http, base_url, auth)
            _check_status_and_lifecycle(http, client, target, base_url, auth, layout)
            (host_home / "meiva.token").chmod(0o644)
            refused = http.get(f"{base_url}{ROOT_STATUS_PATH}", headers=auth)
            _require("unsafe token mode should return 503", ok=refused.status_code == 503)
            _ = RootErrorReply.model_validate_json(refused.content)
            (host_home / "meiva.token").chmod(0o600)
            _check_stage_activate_rollback(
                binary,
                tmp_path,
                http,
                client,
                target,
                base_url,
                auth,
                user_home,
                host_home,
                meiva_home,
                agents_dir,
                layout,
                proc,
            )
    _check_subprocess_online_prune(binary)
    _ = sys.stdout.write(
        "parity_check: all /root/v1/* Pydantic and RootControlClient checks passed\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
