from __future__ import annotations

import json
import plistlib
import re
import sqlite3
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from scripts.host_ops.metaharness_cluster_deploy import (
    HOSTS,
    Host,
    Launchd,
    main,
    release_when_ready,
    render_httpd_conf,
    run_on_fleet,
    running_turns,
    switch_launchd,
    verify_listeners,
)

_AGENT = "0190a000-0000-7295-89f7-87ec4efec668"
_ATTACHMENT = "0190a000-0000-4a11-81b7-180b0c836e49"
_FIXTURE = Path(__file__).with_name("metaharness_httpd.conf")


def _proxy_rules() -> Iterator[tuple[str, str, str]]:
    method = ""
    for raw in render_httpd_conf(_FIXTURE.read_text()).splitlines():
        line = raw.strip()
        if match := re.fullmatch(r"RewriteCond %{REQUEST_METHOD} \^(GET|POST)\$", line):
            method = match[1]
        if match := re.fullmatch(r'RewriteRule "([^"]+)" "([^"]+)" \[P,END\]', line):
            yield (method, match[1], match[2])
        if line.startswith("RewriteRule"):
            method = ""


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/agents"),
        ("GET", "/api/commands"),
        ("GET", "/api/agents/aliases/405"),
        ("GET", "/api/chat/live/agents"),
        ("GET", "/api/status/live"),
        ("GET", "/api/status/usage"),
        ("GET", "/api/status/balances"),
        ("GET", "/api/auth/check"),
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/logout"),
        ("GET", "/api/schedules"),
        ("GET", "/api/schedules/item"),
        ("GET", "/api/schedules/runs"),
        ("GET", "/api/schedules/logs"),
        ("POST", "/api/schedules/start"),
        ("POST", "/api/schedules/stop"),
        ("POST", "/api/schedules/run-now"),
        ("POST", "/api/schedules/delete"),
        ("POST", "/api/attention/focus"),
        *[
            ("GET", f"/api/agents/{_AGENT}/{route}")
            for route in (
                "timeline",
                "stream",
                "history",
                "workspace/to-user",
                "questions",
                "commands",
                "steps",
                "activity",
                "files/list",
                "files/content",
                "files/raw",
                f"attachments/{_ATTACHMENT}",
            )
        ],
        *[
            ("POST", f"/api/agents/{_AGENT}/{route}")
            for route in (
                "inbox",
                "turns/1/cancel",
                "questions/answers",
                "view",
                f"attachments/{_ATTACHMENT}/parts",
                f"attachments/{_ATTACHMENT}/discard",
            )
        ],
    ],
)
def test_active_node_routes_proxy_directly(method: str, path: str) -> None:
    assert [
        (dest)
        for verb, pattern, dest in _proxy_rules()
        if verb == method and re.fullmatch(pattern, path)
    ] == ["http://127.0.0.1:8280$1"]


@pytest.mark.parametrize(
    "path",
    [
        f"/api/agents/{_AGENT}/files/invalid",
        f"/api/agents/{_AGENT}/questions/extra",
        f"/api/agents/{_AGENT}/attachments/{_AGENT}",
        f"/api/agents/{_ATTACHMENT}/questions",
        f"/api/agents/{_AGENT.upper()}/questions",
        f"/api/agents/{_AGENT.replace('-adda', '-7dda')}/questions",
        "/api/agents/405/questions",
        "/api/agents/aliases/0",
        "/api/auth/unknown",
    ],
)
def test_invalid_node_paths_are_not_proxied(path: str) -> None:
    assert not any(re.fullmatch(pattern, path) for _, pattern, _ in _proxy_rules())


@pytest.mark.parametrize("path", ["/", "/login", "/control", "/icon.svg", "/_next/static/chunk.js"])
def test_web_routes_keep_web_backend(path: str) -> None:
    assert [dest for _, pattern, dest in _proxy_rules() if re.fullmatch(pattern, path)] == [
        "http://127.0.0.1:8290/$1"
    ]


def test_render_is_idempotent_and_dry_by_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "httpd.conf"
    original = _FIXTURE.read_text()
    _ = config.write_text(original)
    assert main(["render-httpd-conf", str(config)]) == 0
    rendered = capsys.readouterr().out
    assert rendered == render_httpd_conf(rendered)
    assert config.read_text() == original
    assert main(["render-httpd-conf", str(config), "--apply"]) == 0
    assert config.read_text() == rendered


def test_status_reads_running_turns_host_turns(tmp_path: Path) -> None:
    database = tmp_path / "host.sqlite"
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.execute("CREATE TABLE host_turns (status TEXT)")
        _ = conn.executemany("INSERT INTO host_turns VALUES (?)", [("running",), ("completed",)])
        conn.commit()
    host = Host(str(tmp_path), str(tmp_path), str(database), "/httpd.conf", [], [])
    assert running_turns(host) == 1


def test_status_falls_back_to_legacy_owner_turns(tmp_path: Path) -> None:
    database = tmp_path / "legacy-owner.sqlite"
    with closing(sqlite3.connect(database)) as conn:
        # domain-owner-ok: rolling-deploy fallback test for pre-migration agent.db
        _ = conn.execute("CREATE TABLE owner_turns (status TEXT)")
        # domain-owner-ok: rolling-deploy fallback test for pre-migration agent.db
        _ = conn.executemany("INSERT INTO owner_turns VALUES (?)", [("running",), ("completed",)])
        conn.commit()
    host = Host(str(tmp_path), str(tmp_path), str(database), "/httpd.conf", [], [])
    assert running_turns(host) == 1


def test_fleet_phase_runs_all_hosts_concurrently() -> None:
    barrier = threading.Barrier(4)
    visited: set[str] = set()

    def visit(host: str) -> None:
        _ = barrier.wait(timeout=5)
        visited.add(host)

    run_on_fleet(visit)
    assert visited == set(HOSTS)


def test_dry_deploy_uses_local_plan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    _ = (tmp_path / "REVISION").write_text(commit)
    inventory = tmp_path / "inventory.json"
    record: dict[str, str | list[str]] = dict.fromkeys(
        ("stage_root", "source_basis", "host_db", "httpd_conf"), "/unused"
    )
    record.update(activate=["/usr/bin/false"], rollback=["/usr/bin/false"])
    _ = inventory.write_text(json.dumps(dict.fromkeys(HOSTS, record)))
    assert (
        main(
            ["deploy", "--inventory", str(inventory), "--revision", commit, "--web", str(tmp_path)]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["hosts"] == list(HOSTS)


def test_ready_workers_receive_the_same_cutover_time(tmp_path: Path) -> None:
    go = [time.time() + 8]
    barrier = threading.Barrier(len(HOSTS))
    code = 'printf "READY %s\\n" "$1"; IFS= read -r command; printf "%s" "$command" > "$2"'

    def arm(host: str) -> None:
        argv = ["/bin/sh", "-c", code, "fixture", str(time.time()), str(tmp_path / host)]
        with subprocess.Popen(  # noqa: S603
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as child:
            release_when_ready(child, barrier, go)

    run_on_fleet(arm)
    assert {(tmp_path / host).read_text() for host in HOSTS} == {f"GO {go[0]}"}


def test_managed_cutover_stops_jobs_before_switching_the_release_pointer(tmp_path: Path) -> None:
    original = tmp_path / "original"
    release = tmp_path / "release"
    original.mkdir()
    release.mkdir()
    current = tmp_path / "current"
    current.symlink_to(original)
    plists: list[str] = []
    for name in ("host", "gateway", "web"):
        path = tmp_path / f"{name}.plist"
        _ = path.write_bytes(plistlib.dumps({"Label": name}))
        plists.append(str(path))
    launchd = Launchd("gui/501", str(current), plists)
    calls: list[tuple[str, str, Path]] = []

    def run(*argv: str) -> str:
        calls.append((argv[1], argv[-1], current.readlink()))
        return ""

    switch_launchd(launchd, release, rollback=False, run=run)
    assert [call for call in calls if call[0] == "bootout"] == [
        ("bootout", f"gui/501/{name}", original) for name in ("host", "gateway", "web")
    ]
    assert [call for call in calls if call[0] == "kickstart"] == [
        ("kickstart", f"gui/501/{name}", release) for name in ("host", "gateway", "web")
    ]
    switch_launchd(launchd, release, rollback=True, run=run)
    assert current.readlink() == original


def test_consolidated_agent_host_deploy_plan_accepts_two_plists(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    _ = (tmp_path / "REVISION").write_text(commit)
    inventory = tmp_path / "inventory.json"
    record: dict[str, object] = dict.fromkeys(
        ("stage_root", "source_basis", "host_db", "httpd_conf"), "/unused"
    )
    record["launchd"] = {
        "domain": "gui/501",
        "current": "/unused/current",
        "plists": ["/unused/agent-host.plist", "/unused/web.plist"],
    }
    _ = inventory.write_text(json.dumps(dict.fromkeys(HOSTS, record)))
    assert (
        main(
            [
                "deploy",
                "--inventory",
                str(inventory),
                "--revision",
                commit,
                "--web",
                str(tmp_path),
                "--consolidated-agent-host",
            ]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["consolidated_agent_host"] is True
    assert plan["hosts"] == list(HOSTS)


def test_verify_listeners_enforces_shared_pid_for_consolidated_agent_host() -> None:
    rev = "a" * 40
    shared = {18281: 101, 18282: 101, 8280: 101, 8290: 202}
    split = {18281: 101, 18282: 101, 8280: 303, 8290: 202}
    assert verify_listeners(rev, consolidated=True, listener=shared.get, commit=lambda _: rev)
    assert not verify_listeners(rev, consolidated=True, listener=split.get, commit=lambda _: rev)
    assert verify_listeners(rev, consolidated=False, listener=split.get, commit=lambda _: rev)


def test_render_httpd_conf_handles_multiple_vhosts_and_trailing_proxy_reverse() -> None:
    single = _FIXTURE.read_text().replace(
        "  ProxyPassReverse / http://127.0.0.1:8290/\n",
        "  ProxyPassReverse /api/node http://127.0.0.1:8280/api/node\n"
        "  ProxyPassReverse / http://127.0.0.1:8290/\n",
    )
    static_vhost = "\n".join(
        [
            "<VirtualHost 127.0.0.1:3000 [::1]:3000>",
            "  RewriteEngine On",
            '  RewriteRule "^/(|login/?)$" "http://127.0.0.1:8290/$1" [P,END]',
            "  ProxyPassReverse /api/node http://127.0.0.1:8280/api/node",
            "  ProxyPassReverse / http://127.0.0.1:8290/",
            "</VirtualHost>",
        ]
    )
    multi = "\n".join(
        [
            static_vhost,
            "<VirtualHost 127.0.0.1:8000 [::1]:8000>",
            single,
            "</VirtualHost>",
            "<VirtualHost 127.0.0.1:8304>",
            single,
            "</VirtualHost>",
            "",
        ]
    )

    rendered = render_httpd_conf(multi)
    assert rendered == render_httpd_conf(rendered)
    assert "/api/node" not in rendered
    assert rendered.count("ProxyPassReverse /api http://127.0.0.1:8280/api\n") == 3
    vhosts = [
        m.group(0)
        for m in re.finditer(r"<VirtualHost\b.*?</VirtualHost>", rendered, flags=re.DOTALL)
    ]
    assert len(vhosts) == 3
    assert "RewriteRule" in vhosts[0] and "/api/" not in vhosts[0].replace(
        "ProxyPassReverse /api http://127.0.0.1:8280/api", ""
    )
    for api_vhost in vhosts[1:]:
        assert 'RewriteRule "^(/api/agents(?:/aliases/[1-9][0-9]{0,18})?)$"' in api_vhost
        assert 'RewriteRule "^(/api/commands)$"' in api_vhost
        assert 'RewriteRule "^(/api/schedules/(?:start|stop|run-now|delete))$"' in api_vhost
        assert 'RewriteRule "^(/api/attention/focus)$"' in api_vhost
