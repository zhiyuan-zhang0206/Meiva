#!/usr/bin/env python3

from __future__ import annotations

import argparse
import fcntl
import json
import os
import plistlib
import re
import selectors
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass
from http.client import HTTPResponse
from pathlib import Path
from typing import TypeGuard
from urllib import error, request

_HELP = """Stage an offline MetaHarness release and coordinate the four Mac cutovers.

The inventory is a JSON object keyed by the four SSH aliases. Each host supplies
absolute paths for stage_root, source_basis, host_db, and httpd_conf, and
either a launchd object with domain, current (an existing release symlink), and
plists (the Agent Host, Node Gateway, and Web plists in startup order), or argv
arrays for activate and rollback. The launchd jobs must use the current symlink.
Custom lifecycle commands receive the release directory and target commit.
Each listener must run with a cwd inside the new source or web directory.
The offline Web directory must contain REVISION with the source commit.

Status uses read-only SSH. Deploy defaults to a local plan. Render defaults
to stdout; --apply atomically replaces the input config without reloading it.
"""

HOSTS = ("company-air", "company-mini", "macbook-air", "macmini")
UUID7 = r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_UUID_ALTERNATION = re.compile(rf"\((?:\?:)?{_UUID}(?:\|{_UUID})+\)")
_API_RULE = re.compile(r'^(\s*RewriteRule\s+"\^\(?/api\b[^"]*"\s+")http://127\.0\.0\.1:8290')
_ROSTER_RULE = 'RewriteRule "^(/api/agents(?:/aliases/[1-9][0-9]{0,18})?)$"'
_HISTORY_RULE = f'RewriteRule "^(/api/agents/{UUID7}/history)$"'
_COMMANDS_RULE = 'RewriteRule "^(/api/commands)$"'
_AGENT_COMMANDS_RULE = f'RewriteRule "^(/api/agents/{UUID7}/commands)$"'
_AGENT_STEPS_RULE = f'RewriteRule "^(/api/agents/{UUID7}/steps)$"'
_AGENT_ACTIVITY_RULE = f'RewriteRule "^(/api/agents/{UUID7}/activity)$"'
_SCHEDULES_GET_RULE = 'RewriteRule "^(/api/schedules(?:/(?:item|runs|logs))?)$"'
_SCHEDULES_POST_RULE = 'RewriteRule "^(/api/schedules/(?:start|stop|run-now|delete))$"'
_ATTENTION_POST_RULE = 'RewriteRule "^(/api/attention/focus)$"'
_API_REVERSE = "ProxyPassReverse /api http://127.0.0.1:8280/api"
_API_PREFIXES = (
    'RewriteRule "^(/api/node/',
    'RewriteRule "^/api/node/',
    'RewriteRule "^(/api/',
    'RewriteRule "^/api/',
)
_AUTH_POST_PREFIXES = (
    'RewriteRule "^(/api/node/auth/(?:login|logout))',
    'RewriteRule "^(/api/auth/(?:login|logout))',
)
_ROSTER_PREFIXES = (
    'RewriteRule "^(/api/node/chat/live/agents)',
    'RewriteRule "^(/api/chat/live/agents)',
)
_LEGACY_PREFIX_END = re.compile(r'/api/node(?=$|\s|["()])')
_VHOST_BLOCK = re.compile(r"(<VirtualHost\b.*?</VirtualHost>)", re.DOTALL)
_SERVICES = {"host": 18281, "host_peer": 18282, "gateway": 8280, "web": 8290}
_PROBES = (
    *((port, "/healthz", 200) for port in (18281, 18282)),
    (8280, "/api/agents", 401),
    (8290, "/login", 200),
    (3000, "/login", 200),
    (3000, "/api/agents", 401),
)
_SSH = (
    "/usr/bin/ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ServerAliveInterval=10",
    "-o",
    "ServerAliveCountMax=3",
)


def _normalize_api_prefix(line: str, directive: str) -> str:
    if not directive.startswith(
        ("RewriteRule ", "RewriteCond ", "<LocationMatch ", "ProxyPassReverse ")
    ):
        return line
    updated = _UUID_ALTERNATION.sub(UUID7, line).replace("/api/node/", "/api/")
    return _LEGACY_PREFIX_END.sub("/api", updated)


def _normalize_non_api_section(section: str) -> str:
    return "".join(
        _normalize_api_prefix(line, line.lstrip()) for line in section.splitlines(keepends=True)
    )


def _render_httpd_section(section: str) -> str:
    lines = section.splitlines(keepends=True)
    normalized = _LEGACY_PREFIX_END.sub("/api", section.replace("/api/node/", "/api/"))
    rendered: list[str] = []
    post_additions = [
        rule for rule in (_SCHEDULES_POST_RULE, _ATTENTION_POST_RULE) if rule not in normalized
    ]
    get_additions = [
        rule
        for rule in (
            _ROSTER_RULE,
            _HISTORY_RULE,
            _COMMANDS_RULE,
            _AGENT_COMMANDS_RULE,
            _AGENT_STEPS_RULE,
            _AGENT_ACTIVITY_RULE,
            _SCHEDULES_GET_RULE,
        )
        if rule not in normalized
    ]
    for line in lines:
        directive = line.lstrip()
        indent = line[: len(line) - len(directive)]
        newline = "\r\n" if line.endswith("\r\n") else "\n"
        if directive.startswith(_AUTH_POST_PREFIXES):
            rendered.extend(_method_rules(post_additions, rendered, indent, newline, "POST"))
            post_additions.clear()
        if directive.startswith(_ROSTER_PREFIXES):
            rendered.extend(_method_rules(get_additions, rendered, indent, newline, "GET"))
            get_additions.clear()
        if (
            directive.startswith("ProxyPassReverse / http://127.0.0.1:8290/")
            and _API_REVERSE not in normalized
        ):
            rendered.append(f"{indent}{_API_REVERSE}{newline}")
        updated = _normalize_api_prefix(line, directive)
        rendered.append(_API_RULE.sub(r"\g<1>http://127.0.0.1:8280", updated))
    if get_additions:
        raise ValueError("expected a RewriteRule for the Node live roster")
    if post_additions:
        raise ValueError("expected a RewriteRule for the Node auth login/logout")
    return "".join(rendered)


def render_httpd_conf(config: str) -> str:
    """Normalize Node API prefixes and append missing proxy rules per VirtualHost."""
    if not any(line.lstrip().startswith(_API_PREFIXES) for line in config.splitlines()):
        raise ValueError("expected MetaHarness Node RewriteRule directives")
    if "<VirtualHost" not in config:
        return _render_httpd_section(config)
    rendered_parts: list[str] = []
    for part in _VHOST_BLOCK.split(config):
        if part.startswith("<VirtualHost") and any(
            line.lstrip().startswith(_API_PREFIXES) for line in part.splitlines()
        ):
            rendered_parts.append(_render_httpd_section(part))
        else:
            rendered_parts.append(_normalize_non_api_section(part))
    return "".join(rendered_parts)


def _method_rules(
    rules: list[str], rendered: list[str], indent: str, newline: str, method: str
) -> list[str]:
    if not rules:
        return []
    condition = rendered[-1]
    if condition.strip() != f"RewriteCond %{{REQUEST_METHOD}} ^{method}$":
        raise ValueError(f"expected a {method} guard before the Node route rule")
    return [
        part
        for rule in rules
        for part in (f'{indent}{rule} "http://127.0.0.1:8280$1" [P,END]{newline}', condition)
    ]


def _run(*argv: str, timeout: float = 90) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=timeout).stdout  # noqa: S603


def _replace(path: Path, text: str, *, mode: int) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            _ = stream.write(text)
            stream.flush()
            os.fchmod(stream.fileno(), mode & 0o777)
            os.fsync(stream.fileno())
            _ = temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Launchd:
    domain: str
    current: str
    plists: list[str]


@dataclass(frozen=True)
class Host:
    stage_root: str
    source_basis: str
    host_db: str
    httpd_conf: str
    activate: list[str]
    rollback: list[str]
    launchd: Launchd | None = None
    consolidated_agent_host: bool = False


def _object_of(function: Callable[..., object], /, *args: object, **kwargs: object) -> object:
    return function(*args, **kwargs)


def _is_object(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _is_row(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _object(value: object) -> dict[str, object]:
    if not _is_object(value):
        raise TypeError("expected an inventory object")
    return {_string(key): item for key, item in value.items()}


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("expected a string")
    return value


def _read_host(data: object, *, consolidated_agent_host: bool = False) -> Host:
    values = _object(data)
    consolidated = consolidated_agent_host or bool(values.get("consolidated_agent_host", False))
    paths = [_absolute(values.get(key)) for key in ("stage_root", "source_basis")]
    # domain-owner-ok: rolling-deploy fallback for pre-migration cluster manifest
    raw_host_db = values["host_db"] if "host_db" in values else values.get("owner_db")
    paths.extend([_absolute(raw_host_db), _absolute(values.get("httpd_conf"))])
    if not all(re.fullmatch(r"/[A-Za-z0-9_./-]+", path) for path in paths[:2]):
        raise ValueError("rsync stage_root and source_basis require shell-safe absolute paths")
    launchd = _launchd(values.get("launchd"), consolidated=consolidated)
    if launchd is not None:
        if values.get("activate") or values.get("rollback"):
            raise ValueError("choose launchd or lifecycle commands for each host")
        return Host(paths[0], paths[1], paths[2], paths[3], [], [], launchd, consolidated)
    commands = [_command(values.get(key)) for key in ("activate", "rollback")]
    return Host(
        paths[0], paths[1], paths[2], paths[3], commands[0], commands[1], None, consolidated
    )


def _launchd(value: object, *, consolidated: bool = False) -> Launchd | None:
    if value is None:
        return None
    values = _object(value)
    domain = _string(values.get("domain"))
    current = _absolute(values.get("current"))
    plists = values.get("plists")
    if not re.fullmatch(r"(?:system|gui/[0-9]+|user/[0-9]+)", domain):
        raise ValueError("expected a system, gui/UID, or user/UID launchd domain")
    expected_count = 2 if consolidated else 3
    if not _is_list(plists) or len(plists) != expected_count:
        if consolidated:
            raise ValueError("expected two launchd plists in Agent Host, Web order")
        raise ValueError("expected three launchd plists in Agent Host, Gateway, Web order")
    return Launchd(domain, current, [_absolute(plist) for plist in plists])


def _absolute(value: object) -> str:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("inventory paths must be absolute")
    return value


def _command(value: object) -> list[str]:
    if not _is_list(value) or not value:
        raise ValueError("expected a nonempty lifecycle command argv")
    argv = [_string(arg) for arg in value]
    _ = _absolute(argv[0])
    return argv


def _listener(port: int) -> int | None:
    try:
        pids = _run(
            "/usr/sbin/lsof", "-nP", "-iTCP:" + str(port), "-sTCP:LISTEN", "-t"
        ).splitlines()
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1 and not _object_of(getattr, exc, "stderr"):
            return None
        raise
    if len(set(pids)) != 1:
        raise ValueError(f"multiple listening processes on port {port}")
    return int(pids[0])


def _commit(pid: int) -> str | None:
    cwd = _run("/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn").splitlines()
    path = next((Path(line[1:]) for line in cwd if line.startswith("n/")), None)
    if path is None:
        return None
    for directory in (path, *path.parents):
        marker = directory / "REVISION"
        if marker.is_file():
            revision = marker.read_text().strip()
            return revision if re.fullmatch(r"[a-f0-9]{40}", revision) else None
        if (directory / ".git").exists():
            return _run("/usr/bin/git", "-C", str(directory), "rev-parse", "HEAD").strip()
    return None


def running_turns(host: Host) -> int:
    url = Path(host.host_db).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(url, uri=True, timeout=5)) as db:
        turns_table = (
            "host_turns"
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_turns'"
            ).fetchone()
            is not None
            # domain-owner-ok: rolling-deploy fallback for pre-migration agent.db
            else "owner_turns"
        )
        row = _object_of(
            db.execute(
                f"SELECT count(*) FROM {turns_table} WHERE status = 'running'"  # noqa: S608
            ).fetchone
        )
    if _is_row(row) and len(row) == 1 and isinstance(row[0], int):
        return row[0]
    raise RuntimeError("unexpected Host turn count")


@dataclass(frozen=True)
class Status:
    free_bytes: int
    running_turns: int
    services: dict[str, object]


def _status(host: Host) -> Status:
    services: dict[str, object] = {}
    for name, port in _SERVICES.items():
        pid = _listener(port)
        services[name] = {"pid": pid, "commit": _commit(pid) if pid is not None else None}
    return Status(shutil.disk_usage(host.stage_root).free, running_turns(host), services)


def _preflight(host: Host, minimum: int) -> Status:
    state = _status(host)
    if state.free_bytes < minimum:
        raise ValueError("disk free guard failed")
    if state.running_turns:
        raise ValueError(f"{state.running_turns} Host turns are running")
    return state


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: request.Request,  # noqa: ARG002
        fp: object,  # noqa: ARG002
        code: int,  # noqa: ARG002
        msg: str,  # noqa: ARG002
        headers: object,  # noqa: ARG002
        newurl: str,  # noqa: ARG002
    ) -> None:
        return None


def _healthy(port: int, path: str, expected: int) -> bool:
    opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
    try:
        response = _object_of(opener.open, f"http://127.0.0.1:{port}{path}", timeout=3)
        if not isinstance(response, HTTPResponse):
            return False
        with closing(response):
            return response.status == expected
    except error.HTTPError as exc:
        with closing(exc):
            return exc.code == expected
    except (OSError, error.URLError):
        return False


def verify_listeners(
    revision: str,
    *,
    consolidated: bool = False,
    listener: Callable[[int], int | None] = _listener,
    commit: Callable[[int], str | None] = _commit,
) -> bool:
    pids = {name: listener(port) for name, port in _SERVICES.items()}
    if not all(pid is not None and commit(pid) == revision for pid in pids.values()):
        return False
    return not (consolidated and pids["gateway"] != pids["host"])


def _verify(revision: str, *, consolidated: bool = False) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        failed = [f"{port}{path}" for port, path, code in _PROBES if not _healthy(port, path, code)]
        if not failed and verify_listeners(revision, consolidated=consolidated):
            return
        time.sleep(1)
    raise RuntimeError(f"release health or listener revision check failed for {revision}")


def _stage_config(host: Host, release: Path) -> None:
    original = Path(host.httpd_conf).read_text()
    _ = (release / "httpd.previous").write_text(original)
    candidate = release / "httpd.conf"
    _ = candidate.write_text(render_httpd_conf(original))
    _ = _run("/usr/sbin/httpd", "-t", "-f", str(candidate))


def _reload(path: Path, text: str) -> None:
    _replace(path, text, mode=path.stat().st_mode)
    _ = _run("/usr/sbin/httpd", "-f", str(path), "-k", "graceful", timeout=20)


def _job_targets(launchd: Launchd) -> list[tuple[str, str]]:
    jobs: list[tuple[str, str]] = []
    for plist in launchd.plists:
        with Path(plist).open("rb") as stream:
            definition = _object_of(plistlib.load, stream)
        label = _string(_object(definition).get("Label"))
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", label):
            raise ValueError(f"invalid launchd label in {plist}")
        jobs.append((launchd.domain + "/" + label, plist))
    if len({target for target, _ in jobs}) != len(jobs):
        raise ValueError("each launchd plist must name a different job")
    return jobs


def _loaded(target: str, run: Callable[..., str]) -> bool:
    try:
        _ = run("/bin/launchctl", "print", target)
    except subprocess.CalledProcessError:
        return False
    return True


def switch_launchd(
    launchd: Launchd, release: Path, *, rollback: bool, run: Callable[..., str]
) -> None:
    previous = release / "release.previous"
    current = Path(launchd.current)
    if rollback:
        if not previous.exists():
            return
        destination = Path(previous.read_text())
    else:
        destination = release
        _ = previous.write_text(str(current.readlink()))
    jobs = _job_targets(launchd)
    for target, _ in jobs:
        if _loaded(target, run):
            _ = run("/bin/launchctl", "bootout", target)
    with tempfile.TemporaryDirectory(dir=current.parent) as scratch:
        pointer = Path(scratch) / "release"
        pointer.symlink_to(destination, target_is_directory=True)
        _ = pointer.replace(current)
    for target, plist in jobs:
        _ = run("/bin/launchctl", "bootstrap", launchd.domain, plist)
        _ = run("/bin/launchctl", "kickstart", target)


def _rollback(host: Host, release: Path, revision: str) -> None:
    pending = release / "switch-started"
    if pending.exists():
        attempt = Path(host.stage_root) / ".active-attempt"
        if attempt.read_text() != release.name:
            raise RuntimeError(
                "another cutover owns this host; refusing to restore an older release"
            )
        try:
            if host.launchd is None:
                _ = _run(*host.rollback, str(release), revision, timeout=180)
            else:
                switch_launchd(host.launchd, release, rollback=True, run=_run)
        finally:
            _reload(Path(host.httpd_conf), (release / "httpd.previous").read_text())
        pending.unlink()


def _switch(host: Host, release: Path, revision: str, minimum: int) -> None:
    with (Path(host.stage_root) / ".cutover.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _ = _preflight(host, minimum)
        conf = Path(host.httpd_conf)
        if conf.read_text() != (release / "httpd.previous").read_text():
            raise RuntimeError("Apache configuration changed during staging")
        print(f"READY {time.time()}", flush=True)
        instruction = sys.stdin.readline().split()
        if len(instruction) != 2 or instruction[0] != "GO":
            return
        start = float(instruction[1])
        delay = start - time.time()
        if not 0 < delay < 20:
            raise RuntimeError("missed cutover deadline or host clock differs")
        time.sleep(delay)
        if running_turns(host):
            raise RuntimeError("Host became busy at the cutover barrier")
        _replace(Path(host.stage_root) / ".active-attempt", release.name, mode=0o600)
        (release / "switch-started").touch()
        if host.launchd is None:
            _ = _run(*host.activate, str(release), revision, timeout=180)
        else:
            switch_launchd(host.launchd, release, rollback=False, run=_run)
        _reload(conf, (release / "httpd.conf").read_text())
        _verify(revision, consolidated=host.consolidated_agent_host)


def _remote(phase: str, host: Host, revision: str, release_id: str, minimum: int) -> None:
    release = Path(host.stage_root) / release_id
    if phase == "inspect":
        print(json.dumps(vars(_status(host))))
    elif phase == "preflight":
        print(json.dumps(vars(_preflight(host, minimum))))
    elif phase == "mkdir":
        release.mkdir(mode=0o700)
    elif phase == "stage":
        for component in ("source", "web"):
            if (release / component / "REVISION").read_text().strip() != revision:
                raise ValueError(f"staged {component} revision does not match the target")
        if host.launchd is not None:
            _ = Path(host.launchd.current).readlink()
            for target, _ in _job_targets(host.launchd):
                _ = _run("/bin/launchctl", "print", target)
        _stage_config(host, release)
    elif phase == "switch":
        _switch(host, release, revision, minimum)
    elif phase == "rollback":
        with (Path(host.stage_root) / ".cutover.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _rollback(host, release, revision)
    else:
        raise ValueError(f"unknown remote phase {phase}")


def run_on_fleet(action: Callable[[str], None]) -> None:
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=len(HOSTS)) as pool:
        jobs = {name: pool.submit(action, name) for name in HOSTS}
        for name, job in jobs.items():
            try:
                job.result()
            except Exception as exc:
                failures.append(f"{name}: {exc}")
    if failures:
        raise RuntimeError("\n".join(failures))


@dataclass(frozen=True)
class Fleet:
    inventory: dict[str, Host]
    revision: str
    release_id: str
    minimum: int

    def ssh(self, name: str, phase: str) -> tuple[str, ...]:
        host = self.inventory[name]
        payload = json.dumps(asdict(host))
        code = Path(__file__).read_text()
        argv = (
            "python3",
            "-c",
            code,
            "_remote",
            phase,
            payload,
            self.revision,
            self.release_id,
            str(self.minimum),
        )
        return (*_SSH, name, shlex.join(argv))

    def report(self, name: str, phase: str) -> None:
        result = _run(*self.ssh(name, phase))
        print(name, result.strip(), flush=True)

    def stage(self, name: str, source: Path, web: Path) -> None:
        host = self.inventory[name]
        dest = Path(host.stage_root) / self.release_id
        _ = _run(*self.ssh(name, "mkdir"))
        _ = _run(
            "rsync",
            "-az",
            "--checksum",
            "--safe-links",
            f"--copy-dest={host.source_basis}",
            f"{source}/",
            f"{name}:{dest}/source/",
            timeout=900,
        )
        _ = _run("rsync", "-az", "--safe-links", f"{web}/", f"{name}:{dest}/web/", timeout=900)
        _ = _run(*self.ssh(name, "stage"))

    def cutover(self, name: str, barrier: threading.Barrier, go: list[float]) -> None:
        argv = self.ssh(name, "switch")
        with subprocess.Popen(  # noqa: S603
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as ssh:
            try:
                release_when_ready(ssh, barrier, go)
            except BaseException:
                barrier.abort()
                if ssh.poll() is None:
                    ssh.kill()
                raise


def release_when_ready(
    ssh: subprocess.Popen[str], barrier: threading.Barrier, go: list[float]
) -> None:
    if ssh.stdout is None:
        raise RuntimeError("remote cutover requires a stdout pipe")
    with selectors.DefaultSelector() as waiting:
        _ = waiting.register(ssh.stdout, selectors.EVENT_READ)
        if not waiting.select(timeout=45):
            raise RuntimeError("remote cutover did not reach READY")
        receipt = _string(_object_of(ssh.stdout.readline)).split()
    if len(receipt) != 2 or receipt[0] != "READY":
        raise RuntimeError("remote cutover did not reach READY")
    if not abs(time.time() - float(receipt[1])) < 2:
        raise RuntimeError("remote clock differs by at least two seconds")
    _ = barrier.wait(timeout=45)
    _ = ssh.communicate(f"GO {go[0]}\n", timeout=450)
    if ssh.returncode:
        raise RuntimeError(f"remote cutover failed with SSH exit {ssh.returncode}")


def _deploy(fleet: Fleet, *, web: Path) -> None:
    run_on_fleet(lambda name: fleet.report(name, "preflight"))
    with tempfile.TemporaryDirectory(prefix="metaharness-source-") as temporary:
        source = Path(temporary)
        archive = source / "source.tar"
        _ = _run("git", "archive", "-o", str(archive), fleet.revision)
        tree = source / "tree"
        _ = shutil.unpack_archive(archive, tree, filter="data")
        _ = (tree / "REVISION").write_text(fleet.revision + "\n")
        run_on_fleet(lambda name: fleet.stage(name, tree, web))
    go: list[float] = []
    barrier = threading.Barrier(len(HOSTS), action=lambda: go.append(time.time() + 8))
    try:
        run_on_fleet(lambda name: fleet.cutover(name, barrier, go))
    except RuntimeError as failure:
        try:
            run_on_fleet(lambda name: fleet.report(name, "rollback"))
        except RuntimeError as rollback:
            raise RuntimeError(f"{failure}\nRollback failures:\n{rollback}") from failure
        raise


class _Options(argparse.Namespace):
    command: str
    config: Path
    inventory: Path
    revision: str
    web: Path
    minimum_free_gib: int
    apply: bool = False
    consolidated_agent_host: bool = False


def _parse(argv: list[str]) -> _Options:
    parser = argparse.ArgumentParser(
        description=_HELP, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    render = commands.add_parser("render-httpd-conf")
    _ = render.add_argument("config", type=Path)
    deploy = commands.add_parser("deploy")
    _ = deploy.add_argument("--revision", required=True)
    _ = deploy.add_argument("--web", type=Path, required=True)
    _ = deploy.add_argument("--minimum-free-gib", type=int, default=10)
    status = commands.add_parser("status")
    for sub in (status, deploy):
        _ = sub.add_argument("--inventory", type=Path, required=True)
        _ = sub.add_argument(
            "--consolidated-agent-host",
            action="store_true",
            default=False,
            help="Expect a single agent-host process serving :18281, :18282, and embedded :8280",
        )
    for sub in (deploy, render):
        mode = sub.add_mutually_exclusive_group()
        _ = mode.add_argument("--apply", action="store_true")
        _ = mode.add_argument("--dry-run", action="store_false", dest="apply")
    opts = _Options()
    _ = parser.parse_args(argv, namespace=opts)
    return opts


def main(argv: list[str]) -> int:
    if argv[:1] == ["_remote"]:
        _, phase, payload, revision, release_id, minimum = argv
        host = _object_of(json.loads, payload)
        _remote(phase, _read_host(host), revision, release_id, int(minimum))
        return 0
    args = _parse(argv)
    command = args.command
    if command == "render-httpd-conf":
        path = args.config
        rendered = render_httpd_conf(path.read_text())
        if args.apply:
            _replace(path, rendered, mode=path.stat().st_mode)
        else:
            _ = sys.stdout.write(rendered)
        return 0
    inventory_data = _object_of(json.loads, args.inventory.read_text())
    raw = _object(inventory_data)
    if set(raw) != set(HOSTS):
        raise ValueError("inventory must contain the four MetaHarness SSH aliases")
    inventory = {
        name: _read_host(raw[name], consolidated_agent_host=args.consolidated_agent_host)
        for name in HOSTS
    }
    if command == "status":
        run_on_fleet(lambda name: Fleet(inventory, "", "", 0).report(name, "inspect"))
        return 0
    requested = args.revision
    revision = _run(
        "git", "rev-parse", "--verify", "--end-of-options", f"{requested}^{{commit}}"
    ).strip()
    web = args.web.resolve()
    minimum = args.minimum_free_gib
    if minimum <= 0 or (web / "REVISION").read_text().strip() != revision:
        raise ValueError(
            "expected a positive disk guard and offline Web artifact for the target commit"
        )
    fleet = Fleet(inventory, revision, f"{revision}-{time.time_ns()}", minimum << 30)
    if args.apply:
        _deploy(fleet, web=web)
    else:
        print(
            json.dumps(
                {
                    "hosts": HOSTS,
                    "revision": revision,
                    "web": str(web),
                    "consolidated_agent_host": args.consolidated_agent_host,
                    "phases": ["preflight", "stage", "cutover", "health", "rollback on failure"],
                }
            )
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
        sqlite3.Error,
    ) as exc:
        print(f"metaharness deploy: {exc}", file=sys.stderr)
        sys.exit(1)
