"""In-boundary observer for the verification recipes (Linux container, Tart macOS guest).

Runs inside the boundary after `meiva start`, from the checkout's own interpreter:

    cd ~/.meiva/source && PYTHONPATH=. .venv/bin/python observe.py OUT.json

It checks the started cluster from the outside, the way an operator would, and
writes one JSON document with every check's outcome. A failed check is recorded and
the remaining checks still run, so a partial result keeps its evidence; the exit
status is nonzero when any check failed. A check that cannot apply on this platform
is listed under `not_applicable` with its reason: it neither passes nor fails.

- toolchain: the installed data-plane and runtime versions, Redis on the approved
  8.2 series, pgvector present (apt paths on Linux, the Homebrew kegs on macOS);
- source: the checkout is at the commit the run named and has no changed file;
- services: every service of the verification profile answers its identity probe;
- frontend: the app port answers over HTTP;
- cors: the gateway answers the frontend's exact browser origin, credentialed;
- scripted_agent: an agent driven by the scripted model has executed
  `print(1 + 2)` through the real gateway and agent host, and the recorded output
  body is `3` (not a model claim, not a digit in a timestamp);
- helper_chain (macOS only): the signed permissions helper answers with both desktop
  grants held, and the process tree is launchd -> helper -> meiva-root -> every unit.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import NotRequired, TypedDict

import httpx

from base.host.boundary.fields import int_field, str_field
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

IS_MACOS = sys.platform == "darwin"
SERVICES = frozenset({"gateway", "frontend", "ops", "agent-host"})
PG_BIN = Path("/usr/lib/postgresql/17/bin")
TCC_DB = "/Library/Application Support/com.apple.TCC/TCC.db"
HELPER_TCC_QUERY = (
    "select service, auth_value from access where client = 'com.meiva.permissions-helper'"
)
# The helper's ping, the two desktop grants it must hold, and the lifecycle protocols
# the start admits it by (cli/commands/lifecycle/root_driver.py).
HELPER_PING = {
    "pong": True,
    "preflight_screen": True,
    "ax_trusted": True,
    "root_stop_intent_v1": True,
    "helper_shutdown_v1": True,
}
# System TCC rows for the helper: allowed (auth_value 2) for both desktop services.
HELPER_TCC_ROWS = {"kTCCServiceScreenCapture": 2, "kTCCServiceAccessibility": 2}
AGENT_DEADLINE_S = 120
# The timeline items kept as evidence; the system prompt alone is tens of kilobytes.
EVIDENCE_KINDS = frozenset({"reasoning", "tool_call", "tool_result", "reply"})

Detail = dict[str, object]


class CheckOutcome(TypedDict):
    # meiva:note
    # One check's record in the report: whether it passed, its detail or its error, and how long it took.

    ok: bool
    detail: NotRequired[Detail]
    error: NotRequired[str]
    seconds: NotRequired[float]


def _object(value: object, what: str) -> Detail:
    if not is_object_dict(value):
        raise RuntimeError(f"{what} is {type(value).__name__}, not an object")
    return value


def _objects(value: object, what: str) -> list[Detail]:
    if not is_object_list(value):
        raise RuntimeError(f"{what} is {type(value).__name__}, not an array")
    return [_object(item, f"{what} item") for item in value]


# meiva:note
# The JSON object a gateway answered.
def _answer(response: httpx.Response) -> Detail:
    return _object(object_of(response.json), "the gateway answer")


def _out(argv: list[str]) -> str:
    return subprocess.run(  # noqa: S603 — fixed read-only commands, no shell
        argv, capture_output=True, text=True, timeout=20, check=True
    ).stdout.strip()


def _ports(home: Path) -> dict[str, int]:
    document = _object(object_of(json.loads, (home / "start-intent.json").read_text()), "intent")
    ports = _object(_object(document["record"], "intent record")["ports"], "intent ports")
    return {name: int_field(ports, name) for name in ports}


def _toolchain_linux() -> tuple[dict[str, str], str]:
    versions = {
        "arch": _out(["uname", "-m"]),
        "python": _out([sys.executable, "--version"]),
        "uv": _out(["uv", "--version"]),
        "node": _out(["node", "--version"]),
        "postgres": _out([str(PG_BIN / "postgres"), "--version"]),
        "redis": _out(["redis-server", "--version"]).split(" sha=")[0],
        "pgbouncer": _out(["pgbouncer", "--version"]).splitlines()[0],
    }
    if not Path("/usr/share/postgresql/17/extension/vector.control").is_file():
        raise RuntimeError("pgvector is not installed for PostgreSQL 17")
    return versions, "installed"


def _toolchain_macos(home: Path) -> tuple[dict[str, str], str]:
    """The Homebrew kegs, resolved the way the start resolves them."""
    from base.cluster.dataplane.pg_tools import pg_tool
    from base.cluster.dataplane.pooler import pgbouncer_bin
    from base.host.tool_pins import brew_prefix

    postgres = pg_tool("postgres", home=home)
    versions = {
        "arch": _out(["uname", "-m"]),
        "macos": _out(["sw_vers", "-productVersion"]),
        "python": _out([sys.executable, "--version"]),
        "uv": _out(["uv", "--version"]),
        "node": _out(["node", "--version"]),
        "postgres": _out([str(postgres), "--version"]),
        "redis": _out([str(brew_prefix("redis@8.2") / "bin" / "redis-server"), "--version"]).split(
            " sha="
        )[0],
        "pgbouncer": _out([pgbouncer_bin(), "--version"]).splitlines()[0],
    }
    control = (
        Path(_out([str(pg_tool("pg_config", home=home)), "--sharedir"]))
        / "extension"
        / "vector.control"
    )
    if not control.is_file():
        raise RuntimeError(f"pgvector is not installed for PostgreSQL 17: no {control}")
    return versions, str(control)


def check_toolchain(home: Path, _source: Path) -> Detail:
    versions, pgvector = _toolchain_macos(home) if IS_MACOS else _toolchain_linux()
    if not re.search(r"\bv=8\.2\.\d+$", versions["redis"]):
        raise RuntimeError(f"Redis is not on the approved 8.2 series: {versions['redis']}")
    if "(PostgreSQL) 17." not in versions["postgres"]:
        raise RuntimeError(f"PostgreSQL is not 17: {versions['postgres']}")
    return {"versions": versions, "pgvector": pgvector}


def check_source(_home: Path, source: Path) -> Detail:
    commit = _out(["git", "-C", str(source), "rev-parse", "HEAD"])
    changed = _out(["git", "-C", str(source), "status", "--porcelain"])
    if changed:
        raise RuntimeError(f"the checkout has changed or untracked files:\n{changed}")
    return {"commit": commit, "changed_files": []}


def check_services(home: Path, _source: Path) -> Detail:
    from services.supervision.roster.composition import build_services

    specs = [spec for spec in build_services(home=home) if spec.session in SERVICES]
    if frozenset(spec.session for spec in specs) != SERVICES:
        raise RuntimeError("the checkout does not implement the verification service roster")
    rows: dict[str, Detail] = {}
    for spec in specs:
        if spec.identity_probe is None:
            raise RuntimeError(f"service {spec.session} has no identity probe")
        probe = spec.identity_probe()
        rows[spec.session] = {"verdict": probe.verdict.name, "detail": probe.detail}
    down = sorted(name for name, row in rows.items() if row["verdict"] != "ALIVE")
    if down:
        raise RuntimeError(f"services not alive after a successful start: {down}\n{rows}")
    return {"services": rows}


def check_frontend(home: Path, _source: Path) -> Detail:
    url = f"http://127.0.0.1:{_ports(home)['app']}"
    response = httpx.get(url, timeout=10)
    response.raise_for_status()
    return {"url": url, "status": response.status_code}


def human_secret(home: Path) -> str:
    from dotenv import dotenv_values

    secret = (dotenv_values(home / ".env").get("MEIVA_CLUSTER_SECRET") or "").strip()
    if not secret:
        raise RuntimeError(f"the home has no MEIVA_CLUSTER_SECRET in {home / '.env'}")
    return secret


# meiva:note
# Open a browser session the way the link `meiva start` prints does.
#
# The home's cluster secret is a bearer and not a login password: it asks the gateway for a
# one-time ticket, and the ticket is redeemed (without the bearer) for the session cookie the
# client keeps.
def login(client: httpx.Client, home: Path) -> None:
    issued = client.post(
        "/api/auth/login-ticket", headers={"Authorization": f"Bearer {human_secret(home)}"}
    )
    issued.raise_for_status()
    opened = client.post(
        "/api/auth/login-ticket/redeem", json={"ticket": str_field(_answer(issued), "ticket")}
    )
    opened.raise_for_status()


def check_cors(home: Path, _source: Path) -> Detail:
    ports = _ports(home)
    origin = f"http://127.0.0.1:{ports['app']}"
    with httpx.Client(base_url=f"http://127.0.0.1:{ports['gateway']}", timeout=10) as client:
        login(client, home)
        response = client.get("/api/auth/check", headers={"Origin": origin})
        response.raise_for_status()
        seen = {
            "allow_origin": response.headers.get("access-control-allow-origin"),
            "allow_credentials": response.headers.get("access-control-allow-credentials"),
            "authenticated": _answer(response)["authenticated"],
        }
    if seen != {"allow_origin": origin, "allow_credentials": "true", "authenticated": True}:
        raise RuntimeError(f"the gateway does not answer the frontend origin {origin}: {seen}")
    return {"origin": origin, **seen}


def execution_completed(items: list[Detail], reply: str) -> bool:
    """Judge the executed body, never a digit in its timestamp or a model claim."""
    code = [str_field(i, "payload").strip() for i in items if i["kind"] == "tool_call"]
    replies = [i["payload"] for i in items if i["kind"] == "reply"]
    outputs = [i for i in items if i["kind"] == "tool_result"]
    if code != ["print(1 + 2)"] or reply not in replies or len(outputs) != 1:
        return False
    return _successful_execution_output(outputs[0])


def _successful_execution_output(output: Detail) -> bool:
    header, separator, body = str_field(output, "payload").partition("\n\n")
    return bool(
        separator
        and body.strip() == "3"
        and output["started_at"] is not None
        and output["ended_at"] is not None
        and "cancelled" not in header
        and "timeout" not in header
    )


def check_scripted_agent(home: Path, _source: Path) -> Detail:
    from base.api_contracts.idempotency import PRINCIPAL_SCOPE, SCOPE_HEADER
    from scripts.verify.scripted_reply import REPLY_TEXT

    with httpx.Client(base_url=f"http://127.0.0.1:{_ports(home)['gateway']}", timeout=30) as client:
        login(client, home)
        created = client.post(
            "/api/keyed/v1/agents",
            json={"spawner": "user", "prompt": "Compute 1+2.", "prompt_source": "user"},
            headers={"Idempotency-Key": uuid.uuid4().hex, SCOPE_HEADER: PRINCIPAL_SCOPE},
        )
        created.raise_for_status()
        agent = _answer(created)["id"]
        items: list[Detail] = []
        for _ in range(AGENT_DEADLINE_S):
            timeline = client.get(f"/api/agents/{agent}/timeline/v2")
            timeline.raise_for_status()
            items = [
                {
                    "kind": event["kind"],
                    "payload": body["text"],
                    "started_at": event.get("started_at"),
                    "ended_at": event.get("ended_at"),
                }
                for event in _objects(_answer(timeline)["items"], "the timeline")
                if event["kind"] in EVIDENCE_KINDS and is_object_dict(body := event.get("body"))
            ]
            if execution_completed(items, REPLY_TEXT):
                return {
                    "agent": agent,
                    "model": "scripted message_flow",
                    "timeline": items,
                }
            time.sleep(1)
    raise RuntimeError(f"agent {agent} did not complete scripted execution: {items}")


def ancestry_problem(chain: list[Detail], via: list[int]) -> str | None:
    """Why a process chain does not end `via[0] -> via[1] -> ... -> launchd`, or None.

    `chain` is the process then its parents, nearest first, ending at pid 1; `via` are
    the pids that must be the last links before launchd, each the parent of the one
    before it (anything may sit between the process itself and `via[0]`).
    """
    pids = [row["pid"] for row in chain]
    if pids[-1] != 1 or chain[-1]["name"] != "launchd":
        return f"the chain does not end at launchd: {chain}"
    if pids[len(pids) - 1 - len(via) : -1] != via:
        return f"the chain does not run through {via} just under launchd: {chain}"
    return None


def process_chain(pid: int) -> list[Detail]:
    """The process and its parents up to and including launchd, nearest first."""
    import psutil

    process = psutil.Process(pid)
    chain: list[Detail] = [{"pid": p.pid, "name": p.name()} for p in (process, *process.parents())]
    return chain[: [row["pid"] for row in chain].index(1) + 1]


def _tree_problems(
    status: Detail, root_pid: int, helper_pid: int, chains: dict[str, list[Detail]]
) -> list[str]:
    """What is wrong with the root's units: each must run, sit under root and helper, and
    together they must be exactly the verification profile's services. Fills `chains`."""
    problems: list[str] = []
    for unit in _objects(status["units"], "the root's units"):
        unit_id = str_field(unit, "id")
        if unit["state"] != "running":
            problems.append(f"unit {unit_id} is {unit['state']}")
            continue
        chains[unit_id] = process_chain(int_field(unit, "pid"))
        problems.append(ancestry_problem(chains[unit_id], [root_pid, helper_pid]) or "")
    units = frozenset(str_field(unit, "id") for unit in _objects(status["units"], "the units"))
    if units != SERVICES:
        problems.append(f"the root runs units {sorted(units)}, expected {sorted(SERVICES)}")
    return [problem for problem in problems if problem]


def _helper_signature(home: Path) -> list[str]:
    """The installed helper's designated requirement and CDHash (`codesign -d` prints the
    requirement on stdout and the signature details on stderr)."""
    from base.paths import permissions_helper_app_dir

    app = permissions_helper_app_dir(home=home) / "MeivaPermissionsHelper.app"
    signing = subprocess.run(  # noqa: S603 — fixed read-only command, no shell
        ["codesign", "-dv", "-r-", "--verbose=4", str(app)],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    wanted = ("designated =>", "CDHash=")
    return [
        line for line in (signing.stdout + signing.stderr).splitlines() if line.startswith(wanted)
    ]


def check_helper_chain(home: Path, _source: Path) -> Detail:
    """The signed helper holds both desktop grants and owns the tree: launchd -> helper
    -> meiva-root -> every unit. Reads the helper, the root and the system TCC database;
    changes nothing."""
    from base.native_process.root_control.client import RootClient
    from base.paths import root_run_dir
    from base.sessions.helperproc import helper_client

    helper = helper_client(home=home)

    ping: Detail = dict(helper.ping())
    seen = {key: ping[key] for key in HELPER_PING}
    if seen != HELPER_PING:
        raise RuntimeError(f"the helper's ping is {seen}, expected {HELPER_PING}")
    helper_pid = int_field(ping, "pid")
    keeper: Detail = dict(helper.root_status())
    root_pid = int_field(keeper, "pid")
    if keeper["state"] != "running" or keeper["run_dir"] != str(root_run_dir(home)):
        raise RuntimeError(f"the helper does not keep this home's running root: {keeper}")
    reply: Detail = dict(RootClient(root_run_dir(home) / "meiva-root.sock", timeout=10).status())
    status = _object(reply["result"], "the root's status")
    root = _object(status["root"], "the root's status root")
    if root["pid"] != root_pid:
        raise RuntimeError(f"the helper keeps root {root_pid}, the root reports {root}")
    chains = {"helper": process_chain(helper_pid), "root": process_chain(root_pid)}
    problems = [
        ancestry_problem(chains["helper"], [helper_pid]),
        ancestry_problem(chains["root"], [root_pid, helper_pid]),
        *_tree_problems(status, root_pid, helper_pid, chains),
    ]
    if any(problems):
        raise RuntimeError("; ".join(problem for problem in problems if problem))
    rows = _out(["sqlite3", "-readonly", TCC_DB, HELPER_TCC_QUERY])
    tcc = {line.split("|")[0]: int(line.split("|")[1]) for line in rows.splitlines()}
    if tcc != HELPER_TCC_ROWS:
        raise RuntimeError(
            f"the system TCC rows for the helper are {tcc}, expected {HELPER_TCC_ROWS}"
        )
    return {"ping": ping, "chains": chains, "tcc": tcc, "signature": _helper_signature(home)}


CHECKS: dict[str, Callable[[Path, Path], Detail]] = {
    "toolchain": check_toolchain,
    "source": check_source,
    "services": check_services,
    "frontend": check_frontend,
    "cors": check_cors,
    "scripted_agent": check_scripted_agent,
    "helper_chain": check_helper_chain,
}
# Checks that exist on one platform only; any other check runs everywhere.
ONLY_ON_MACOS = {"helper_chain": "the permissions helper and launchd exist on macOS only"}


def applicable_checks(
    *,
    macos: bool,
) -> tuple[dict[str, Callable[[Path, Path], Detail]], dict[str, str]]:
    """The checks that run on this platform, and why each remaining one does not."""
    if macos:
        return dict(CHECKS), {}
    return (
        {name: check for name, check in CHECKS.items() if name not in ONLY_ON_MACOS},
        dict(ONLY_ON_MACOS),
    )


def _cgroup(name: str) -> str | None:
    """A cgroup v2 value of this container (memory.peak, memory.max), None when absent."""
    path = Path("/sys/fs/cgroup") / name
    return path.read_text().strip() if path.is_file() else None


def memory_report() -> Detail:
    """What the whole run needed: the container's cgroup on Linux, the guest's size and
    swap on macOS (a guest has no cgroup, so no peak is recorded there)."""
    if not IS_MACOS:
        return {"peak_bytes": _cgroup("memory.peak"), "limit_bytes": _cgroup("memory.max")}
    return {
        "peak_bytes": None,
        "not_applicable": "memory.peak is a Linux cgroup value",
        "hw_memsize_bytes": int(_out(["sysctl", "-n", "hw.memsize"])),
        "swap": _out(["sysctl", "-n", "vm.swapusage"]),
    }


class Report(TypedDict):
    at: float
    platform: str
    result: str
    memory: Detail
    checks: dict[str, CheckOutcome]
    not_applicable: dict[str, str]


def observe(home: Path, source: Path) -> Report:
    """Run every applicable check, recording each outcome; never stop at the first failure."""
    runnable, not_applicable = applicable_checks(macos=IS_MACOS)
    checks: dict[str, CheckOutcome] = {}
    for name, check in runnable.items():
        started = time.monotonic()
        try:
            outcome = CheckOutcome(ok=True, detail=check(home, source))
        except Exception as error:
            outcome = CheckOutcome(ok=False, error=f"{type(error).__name__}: {error}")
        outcome["seconds"] = round(time.monotonic() - started, 3)
        checks[name] = outcome
    return Report(
        at=time.time(),
        platform=sys.platform,
        result="passed" if all(row["ok"] for row in checks.values()) else "failed",
        memory=memory_report(),
        checks=checks,
        not_applicable=not_applicable,
    )


def main() -> int:
    out = Path(sys.argv[1])
    home = Path.home() / ".meiva"
    report = observe(home, home / "source")
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(
        json.dumps(
            {
                "result": report["result"],
                "checks": {k: v["ok"] for k, v in report["checks"].items()},
            }
        )
    )
    return 0 if report["result"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
