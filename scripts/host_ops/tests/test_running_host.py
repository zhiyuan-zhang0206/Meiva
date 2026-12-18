from __future__ import annotations

import dataclasses
import json
import shlex
import socket
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from base.host.host_bootstrap import default_local_token_file
from scripts.host_ops.host_deploy.fleet_config import FleetHostTarget
from scripts.host_ops.host_deploy.plist import ShellRun
from scripts.host_ops.host_deploy.running_host import backup_host_db, drain_host


def _target(tmp_path: Path) -> FleetHostTarget:
    return FleetHostTarget(
        name="mini",
        ssh_target=None,
        host_home=str(tmp_path / "host"),
        python_bin="/opt/py/bin/python3",
        uv_bin="/opt/uv/bin/uv",
        node_bin="/opt/node/bin/node",
        pnpm_bin="/opt/pnpm/bin/pnpm",
        host_label="io.meiva.host.mini",
        web_label=None,
    )


def _sh(script: str) -> tuple[int, bytes]:
    """The local shell, as the cutover reaches a host it runs on."""
    done = subprocess.run(["sh", "-c", script], capture_output=True, check=False)  # noqa: S603
    return done.returncode, done.stdout


def _scripted(code: int) -> tuple[ShellRun, list[str]]:
    scripts: list[str] = []

    def run(script: str) -> tuple[int, bytes]:
        scripts.append(script)
        return code, b"running"

    return run, scripts


def test_drain_proceeds_only_on_defined_outcomes(tmp_path: Path) -> None:
    target = _target(tmp_path)
    for code in (0, 3, 4):
        run, scripts = _scripted(code)
        assert drain_host(run, target, f"{target.host_home}/releases/rel-x") == code
        assert "/host-local/quiesce" in scripts[0]
        assert f"{target.drain_timeout_s}" in scripts[0]
    with pytest.raises(RuntimeError, match="no quiesce route; nothing was changed"):
        _ = drain_host(_scripted(6)[0], target, f"{target.host_home}/releases/rel-x")
    # 1 is what a snippet that raised (for example on a host.json key it no longer finds) exits.
    for code in (1, 5, 255):
        with pytest.raises(RuntimeError, match=f"exit {code}\\); nothing was changed"):
            _ = drain_host(_scripted(code)[0], target, f"{target.host_home}/releases/rel-x")


_REPO = Path(__file__).resolve().parents[3]
_HOST_TOKEN = "d" * 40


class _Quiesce(BaseHTTPRequestHandler):
    seen: ClassVar[list[tuple[str, str | None]]] = []

    def do_POST(self) -> None:
        _ = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).seen.append((self.path, self.headers["Authorization"]))
        body = b'{"drained": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        _ = self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def _drain_release(tmp_path: Path) -> str:
    """A release whose venv python is this interpreter with this checkout on its path."""
    release = tmp_path / "release"
    python = release / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    _ = python.write_text(
        f'#!/bin/sh\nPYTHONPATH={shlex.quote(str(_REPO))} exec {shlex.quote(sys.executable)} "$@"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    return str(release)


def _written_host_json(home: Path, *, port: int) -> None:
    """A bootstrap-only `host.json`: no roster and no conventional `local_token_file`."""
    home.mkdir(parents=True, exist_ok=True)
    token = default_local_token_file(home)
    _ = token.write_text(_HOST_TOKEN + "\n", encoding="utf-8")
    token.chmod(0o600)
    bootstrap = {
        "node": "mini",
        "cluster": "c",
        "port": port,
        "peer": {"port": port + 1, "cluster_token_file": str(home / "cluster-peer.token")},
    }
    _ = (home / "host.json").write_text(json.dumps(bootstrap), encoding="utf-8")


def test_drain_snippet_quiesces_a_host_with_the_current_host_json(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Quiesce)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        target = dataclasses.replace(_target(tmp_path), drain_timeout_s=5.0)
        _written_host_json(Path(target.host_home), port=server.server_address[1])
        _Quiesce.seen.clear()
        assert drain_host(_sh, target, _drain_release(tmp_path)) == 0
    finally:
        server.shutdown()
        server.server_close()
    assert _Quiesce.seen == [("/host-local/quiesce", f"Bearer {_HOST_TOKEN}")]


def test_drain_snippet_reports_a_stopped_host_and_refuses_a_broken_config(tmp_path: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = int(probe.getsockname()[1])
    target = dataclasses.replace(_target(tmp_path), drain_timeout_s=5.0)
    home = Path(target.host_home)
    _written_host_json(home, port=closed)
    release = _drain_release(tmp_path)
    assert drain_host(_sh, target, release) == 4
    default_local_token_file(home).unlink()
    with pytest.raises(RuntimeError, match="exit 1\\); nothing was changed"):
        _ = drain_host(_sh, target, release)


def _host_db(home: Path, rows: int) -> Path:
    """A WAL `host.db` with `rows` rows, checkpointed so the file alone holds them."""
    database = home / "state" / "host.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, autocommit=True)) as conn:
        _ = conn.execute("PRAGMA journal_mode=wal")
        _ = conn.execute("CREATE TABLE agents(id INTEGER PRIMARY KEY, name TEXT)")
        _ = conn.executemany("INSERT INTO agents(name) VALUES (?)", [("a" * 200,)] * rows)
        _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return database


def test_backup_copies_a_serving_host_db_into_the_cutover_dir_and_verifies_it(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    home = Path(target.host_home)
    database = _host_db(home, 3)
    with closing(sqlite3.connect(database, autocommit=True)) as serving:
        _ = serving.execute("INSERT INTO agents(name) VALUES ('live')")
        copy = backup_host_db(_sh, target, _drain_release(tmp_path), "rel-new")
    assert copy == f"{home}/state/backups/cutover-rel-new/host.db"
    with closing(sqlite3.connect(f"{Path(copy).as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT count(*) FROM agents").fetchone() == (4,)
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def test_backup_refuses_a_missing_host_db_and_a_copy_that_fails_quick_check(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    release = _drain_release(tmp_path)
    with pytest.raises(
        RuntimeError, match=r"host\.db backup failed \(exit 1\); nothing was changed"
    ):
        _ = backup_host_db(_sh, target, release, "rel-new")
    database = _host_db(Path(target.host_home), 200)
    page = 4096
    raw = bytearray(database.read_bytes())
    raw[2 * page : 3 * page] = b"\xff" * page
    _ = database.write_bytes(bytes(raw))
    with pytest.raises(
        RuntimeError, match=r"nothing was changed: quick_check of the copy: .*malformed"
    ):
        _ = backup_host_db(_sh, target, release, "rel-new")
