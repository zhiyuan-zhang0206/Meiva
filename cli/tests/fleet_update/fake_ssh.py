# meiva:note
# The `ssh` the fleet-update tests put first on the PATH: a program, not a stand-in function. It
# is run once per command the window sends, as a child of the window, so everything between them
# is the real thing -- argv, stdin, the exit status and the lines the window reads back.
#
# On the other side it plays a small cluster. The cluster's state lives in a JSON file the test
# writes before the run and reads after it (`FLEET_CLUSTER_STATE`); this program applies each
# command to that state the way the hosts would, records the effects it accepted, and refuses
# production's forbidden orders at the offending command -- a gateway stop or start while a
# runner is up, a runner start before the gateway, a switch before its stop, a macOS start that
# is not the one-shot LaunchAgent. A refusal is recorded as a violation the test reads back, and
# the command exits non-zero. Standard library only: it runs once per command, so startup is the
# cost.
# meiva:link cli/tests/fleet_update/docs/fleet-update-harness.md
# meiva:note
# The state this double reads and writes (`FLEET_CLUSTER_STATE`), declared here because the file
# keeps its bookkeeping untyped on purpose: it is a program-level double — the `ssh` the tests put
# on PATH, playing a cluster — so its state is the double's own and not a format production reads.
# `fleet_update_cluster.py` writes the JSON (`_state`) and adopts it back (`_adopt`); this is the
# schema both sides share, and a field rename changes this note with it.
#
# - `old`, `new`: str — the commit each host runs, and the one the window moves it to.
#   `clean`: str — the clean-tree check a switch must carry.
# - `hosts`: dict[alias -> host]. The aliases are `gw` (gateway, Linux), `mac` (Darwin) and `lin`
#   (Linux). A host carries `up`: bool (its daemon runs), `head`: str, `os`: "Linux" | "Darwin",
#   `dirty`: int, `hook`: "yes" | "no", `active`: "yes" | "no", `stop_message`: "yes" | "no"
#   (whether its `meiva stop` takes `--message`), and the helper facts a test stages on that one
#   host: `helper`: "present" | "absent", `facts_rc`: int, `probe_error`: str (replaces the whole
#   answer), `recorded_hash`, `cert_root`: str, `loaded`, `valid`, `stale`: "yes" | "no",
#   `drop_fact`: str (the fact line to leave out).
# - `host_up`: dict[alias -> bool] — the daemon each lifecycle file still shows running; a stop
#   that failed and left it up differs from `hosts[alias]["up"]` on purpose (#5438 shape).
# - `journal`: dict[alias -> journal | None] — the last stop journal the host holds:
#   `{"operation": str, "complete": bool, "result": {"rc": int, "error": str | None}}`.
#   `journal_after_stop`: dict[alias -> journal | None] — what the host shows instead when
#   `meiva stop` exits 0 without a completed stop.
# - `stop_fails`: dict[alias -> int] (the stop's exit code), `stop_fails_leaves_up`: list[alias]
#   (the stops that take the daemon down), `recover_fails`: list[alias] (a start that fails), and
#   `fail`: dict["<kind>|<alias>" -> int] for every other effect kind — `fetch`, `prestage`,
#   `switch`, `rollback` (a switch back to `old`), `start`, `oneshot`, `refresh`, `evidence`, `pre-verify`, `schedules-verify`,
#   `plugins-verify`, `sessions-verify`, `silence-open`, `silence-close`.
# - `die_at`: dict[alias -> kind] and `dead`: list[alias] — a host that goes dark: the moment it
#   attempts an effect of its `die_at` kind that command and every later one to it exit 255 with
#   ssh's connection-timeout text (the 2026-11-24 company-mini shape), and it is listed in `dead`.
# - `outside`: list[alias] — runners the test expects the window to leave out while they still run;
#   the gateway's stop is not held back by them (as for a dark host or a failed stop).
# - `effects`: list[[kind, alias]] — every effect accepted, in order; `run_started_at`: int — the
#   index into `effects` where the current window started.
# - `commands`: list[[alias, command]] — every invocation this double received, for order checks.
# - `running_agents`: list[int] and `messages`: list[[int, str]] — the directory and
#   delivered messages observed by a real scheduled worker.
# - `names`: dict[alias -> str] — the machine name the host reports; `silent`, `hidden`:
#   list[alias] — hosts the roster shows offline, and hosts it leaves out. `laptop`:
#   `{"row": list[object]} | None` — one extra roster row of five values (online,
#   identity_mismatch, head_sha, running_sha, serve_agent_runner) under the name `laptop`.
# - `roster_lag`: int (reads still answered as stale), `roster_reply`: str | None (a raw answer),
#   `roster_reads`: int (how many the window made).
# - `silence_open`: bool, `silence_hours`: float, `silence_comment`: str, `silence_reply`:
#   str | None — the Grafana silence the window opened, and the answer a test substitutes.
# - `programs`: dict["gateway" | "silence" -> str] — the source of each program the
#   window ships over stdin, so the double answers only the shipped text.
# - `output`: str — a line emitted before every answer; `incomplete`: dict[alias -> str] — the
#   converge evidence a host reports, verbatim; `stored_schedules`: [int, list[str]] — the
#   schedules verification answers, and its exit code; `helper_hash`, `helper_cert_root`: str —
#   the healthy helper every host reports unless it stages its own.
# - `root_checks`: dict[alias -> [rc, verdict]] — what NEW's check of the root a host keeps answers
#   (`same`, `none` or `changed: <refusal>`) and the exit code it reports.
# - `barriers`: dict[wave -> list[participant]] — the concurrency the test expects of one wave;
#   `violations`: list[str] — every order the double refused, prefixed by the alias.
#
# A program-level double may keep this bookkeeping untyped on the conditions
# `docs/conventions/testing.md` states; this note is the declaration they require.
# meiva:link docs/conventions/testing.md

from __future__ import annotations

import fcntl
import json
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Any

State = dict[str, Any]


class Sim:
    def __init__(self, state: State) -> None:
        self.s = state

    def _runners_up(self) -> bool:
        left_out = {*self.s["stop_fails"], *self.s["dead"], *self.s["outside"]}
        return any(h["up"] for a, h in self.s["hosts"].items() if a != "gw" and a not in left_out)

    def _failure(self, kind: str, alias: str) -> int:
        return int(self.s["fail"].get(f"{kind}|{alias}", 0))

    # meiva:note
    # One stop: a staged failure keeps its daemon only when the test says so.
    def _stop(self, alias: str, host: State, command: str) -> int:
        assert not (alias == "gw" and self._runners_up()), "gateway stopped before a runner"
        if host["stop_message"] == "no":
            assert "--message" not in command and "--no-message" not in command, (
                "legacy host received --message/--no-message"
            )
        rc = int(self.s["stop_fails"].get(alias, 0))
        if not rc or alias not in self.s["stop_fails_leaves_up"]:
            host["up"] = False
            self.s["host_up"][alias] = False
        self.s["journal"][alias] = {
            "operation": "stop",
            "complete": True,
            "result": {"rc": rc, "error": None if not rc else "RuntimeError: helper busy"},
        }
        if alias in self.s["journal_after_stop"]:
            self.s["journal"][alias] = self.s["journal_after_stop"][alias]
        return rc

    def _switch(self, host: State, command: str) -> None:
        target = self.s["old"] if self.s["old"] in command else self.s["new"]
        assert not host["up"] and target in command, "switched a running host"
        assert self.s["clean"] in shlex.split(command)[2], "no clean-tree check after switch"
        assert "uv sync --frozen --compile-bytecode --reinstall-package meiva" in command
        host["head"] = target

    def _start(self, kind: str, alias: str, host: State) -> int:
        assert (kind == "oneshot") == (host["os"] == "Darwin"), "a macOS start must be a one-shot"
        gateway_ok = self.s["hosts"]["gw"]["up"] if alias != "gw" else not self._runners_up()
        assert gateway_ok, "started a host out of gateway-first order"
        if alias in self.s["recover_fails"]:
            return 1
        host["up"] = True
        self.s["host_up"][alias] = True
        return 0

    def _effect(self, kind: str, alias: str, host: State, command: str) -> int:
        self.s["effects"].append([kind, alias])
        if self.s["die_at"].get(alias) == kind:
            self.s["dead"].append(alias)
            return 255
        if rc := self._failure(kind, alias):
            return rc
        if kind == "prestage":
            fresh = [k for k, a in self.s["effects"][self.s["run_started_at"] : -1] if a == alias]
            assert "stop" not in fresh, "prestaged after stopping"
            assert self.s["new"] in command, "prestage did not target NEW"
        elif kind == "stop":
            return self._stop(alias, host, command)
        elif kind in ("switch", "rollback"):
            self._switch(host, command)
        elif kind in ("start", "oneshot"):
            return self._start(kind, alias, host)
        elif kind == "refresh":
            assert "--force" not in command
        return 0

    def _reported(self, alias: str, host: State, emit: list[str]) -> int:
        for key in ("head", "dirty", "hook", "active", "stop_message"):
            emit.append(f"{key}={host[key]}")
        journal = self.s["journal"].get(alias)
        emit.append(f"op={'' if journal is None else json.dumps(journal)}")
        emit.append(f"root={'up' if host['up'] else 'down'}")
        return 0

    def _roster_json(self) -> str:
        if self.s["roster_reply"] is not None:
            return str(self.s["roster_reply"])
        online = self.s["roster_lag"] <= 0
        self.s["roster_reads"] += 1
        self.s["roster_lag"] -= 1
        keys = (
            "name",
            "online",
            "identity_mismatch",
            "head_sha",
            "running_sha",
            "serve_agent_runner",
        )
        values: list[list[Any]] = [
            [
                self.s["names"][a],
                h["up"] and online and a not in self.s["silent"],
                False,
                h["head"],
                h["head"],
                True,
            ]
            for a, h in self.s["hosts"].items()
            if a not in self.s["hidden"]
        ]
        if self.s["laptop"]:
            values.append(["laptop", *self.s["laptop"]["row"]])
        return json.dumps([dict(zip(keys, row, strict=True)) for row in values])

    def _gateway_program(self, alias: str, command: str, emit: list[str]) -> int:
        if " - bootstrap" in command:
            if rc := self._failure("bootstrap", alias):
                emit.append("gateway bootstrap failed")
                return rc
            return 0
        assert " - roster" in command, command
        emit.append(self._roster_json())
        return 0

    def handle(self, alias: str, command: str, stdin: str, emit: list[str]) -> int:
        self.s["commands"].append([alias, command])
        host = self.s["hosts"][alias]
        if alias in self.s["dead"]:
            emit.append(f"ssh: connect to host {alias} port 22: Connection timed out")
            return 255
        emit.append(self.s["output"])
        programs = self.s["programs"]
        if " agents " in command:
            return self._agents(command, emit)
        if command == "uname -s":
            emit.append(str(host["os"]))
            return 0
        if '"head=$(git rev-parse HEAD)"' in command:
            return self._reported(alias, host, emit)
        if "ConfiguredMachineIdentity(ConfigBoot()).name()" in command:
            emit.append(self.s["names"][alias])
            return 0
        if stdin == programs["gateway"]:
            return self._gateway_program(alias, command, emit)
        if stdin == programs["silence"]:
            return self._silence(alias, command, emit)
        if "agent_host.pid" in command:
            return self._evidence(alias, emit)
        if "helper-signing.py" in command and " facts" in command:
            emit.append(self._helper_facts(host))
            return 0
        if "converge-incomplete.json" in command:
            return self._incomplete(alias, emit)
        if "pre-update-root-check" in command:
            if rc := self._failure("root-check", alias):
                return rc
            return self._root_check(alias, command, emit)
        return self._verify_or_effect(alias, host, command, emit)

    def _verify_or_effect(self, alias: str, host: State, command: str, emit: list[str]) -> int:
        if prepare_args := command.partition('"$W" prepare ')[2]:
            target = prepare_args.split(maxsplit=1)[0]
            return self._fleet_probe(alias, "prepare", target, emit)
        if marker := command.partition("-m cli.fleet_update.probes ")[2]:
            return self._fleet_probe(alias, marker.split(maxsplit=1)[0], host["head"], emit)
        if "verify" in command:
            return self._verify(alias, command, emit)
        return self._effect_for(alias, host, command, emit)

    def _fleet_probe(self, alias: str, phase: str, target: str, emit: list[str]) -> int:
        override = self.s["probe_replies"].get(f"{phase}|{alias}")
        if override is not None:
            rc, reply = override
            emit.append(reply)
            return rc
        if phase == "supervision":
            emit.append(f"FLEET_SUPERVISION={target} {'d' * 64} 2 running units")
        elif phase == "refresh-mirror":
            assert self.s["hosts"]["gw"]["up"], "refreshed runner mirror before gateway started"
            emit.append(f"domain mirror: target {target}, config {'c' * 64}")
        else:
            emit.append(
                "FLEET_DOMAIN="
                + json.dumps(
                    {
                        "version": 2,
                        "target": target,
                        "scope": "local" if alias == "gw" else "runner",
                        "config": "c" * 64,
                        "schema": "e" * 64,
                        "applied": "e" * 64,
                        "components": {
                            "config": "ready",
                            "schema": "ready",
                            "checkpoint": "ready",
                            "code-floor": "ready",
                        },
                    }
                )
            )
        return 0

    def _agents(self, command: str, emit: list[str]) -> int:
        emit[:] = [line for line in emit if line]
        if " agents ls " in command:
            emit.append("id status machine label")
            emit.extend(f"{target} running gw worker" for target in self.s["running_agents"])
            return 0
        wrapped = shlex.split(command)
        words = shlex.split(wrapped[-1] if wrapped[0] in {"bash", "zsh"} else command)
        index = words.index("send")
        self.s["messages"].append([int(words[index + 1]), words[index + 2]])
        return 0

    def _evidence(self, alias: str, emit: list[str]) -> int:
        if rc := self._failure("evidence", alias):
            return rc
        emit.append(f"host={'up' if self.s['host_up'][alias] else 'down'}")
        journal = self.s["journal"].get(alias)
        if journal is not None:
            emit.append(json.dumps(journal))
        return 0

    def _effect_for(self, alias: str, host: State, command: str, emit: list[str]) -> int:
        kinds = {
            "git fetch": "fetch",
            "meiva-prestage": "prestage",
            'meiva" stop': "stop",
            "--detach": "switch",
            "launchctl bootstrap": "oneshot",
            'meiva" start': "start",
            "packages refresh": "refresh",
        }
        kind = next(k for s, k in kinds.items() if s in command)
        if kind == "switch" and self.s["old"] in command:
            kind = "rollback"
        if kind == "refresh":
            emit.append("  summary: applied 2, conflict 1")
        return self._effect(kind, alias, host, command)

    # meiva:note
    # The helper facts one host reports; a test stages a host by editing its dict, exactly as the
    # owner module would report it, so no assertion needs a real machine.
    def _helper_facts(self, host: State) -> str:
        if error := host.get("probe_error"):
            return f"h_error={error}"
        helper = host.get("helper", "present")
        lines = [f"h_rc={host.get('facts_rc', 0)}", f"h_helper={helper}"]
        if helper == "absent":
            return "\n".join(lines)
        facts = {
            "recorded_hash": host.get("recorded_hash", self.s["helper_hash"]),
            "expected_hash": self.s["helper_hash"],
            "loaded": host.get("loaded", "no"),
            "valid": host.get("valid", "yes"),
            "cert_root": host.get("cert_root", self.s["helper_cert_root"]),
            "signed_at": "2026-10-22T00:00:00+00:00",
        }
        lines += [f"h_{name}={value}" for name, value in facts.items()]
        stale = "no" if facts["recorded_hash"] == facts["expected_hash"] else "yes"
        lines.append(f"h_stale={host.get('stale', stale)}")
        dropped = host.get("drop_fact")
        return "\n".join(
            line for line in lines if dropped is None or not line.startswith(f"h_{dropped}=")
        )

    def _incomplete(self, alias: str, emit: list[str]) -> int:
        recorded = self.s["incomplete"].get(alias)
        if recorded is None:
            return 1
        emit.extend(recorded.splitlines())
        return 0

    def _silence(self, alias: str, command: str, emit: list[str]) -> int:
        assert alias == "gw", "the silence is Grafana's: it runs on the gateway host"
        script = shlex.split(command)[2]
        verb, *rest = shlex.split(script.partition('/bin/python" - ')[2])
        self.s["effects"].append([f"silence-{verb}", alias])
        if self.s["silence_reply"] is not None:
            emit.append(self.s["silence_reply"])
            return 0
        if verb == "open":
            self.s["silence_hours"] = float(rest[rest.index("--hours") + 1])
            self.s["silence_comment"] = rest[rest.index("--comment") + 1]
            self.s["silence_open"] = True
            emit.append("SILENCE opened id=s1 until=later")
        else:
            self.s["silence_open"] = False
            emit.append("SILENCE closed 1")
        return 0

    # meiva:note
    # NEW's answer about the root a host keeps: `root_checks[alias]` is `[rc, verdict]`, and a host
    # a test does not stage reports the same generation. It is a read, asked before any stop.
    def _root_check(self, alias: str, command: str, emit: list[str]) -> int:
        assert self.s["new"] in command, "the root check did not target NEW"
        fresh = [k for k, _ in self.s["effects"][self.s["run_started_at"] :]]
        assert "stop" not in fresh, "the kept root was checked after a service stopped"
        self.s["effects"].append(["root-check", alias])
        rc, verdict = self.s["root_checks"].get(alias, [0, "same"])
        emit.append(f"ROOT_GENERATION={verdict}")
        emit.append(f"ROOT_CHECK_RC={rc}")
        return 0

    def _verify(self, alias: str, command: str, emit: list[str]) -> int:
        kind = (
            "pre-verify"
            if "pre-update-verify" in command
            else "schedules-verify"
            if "schedules verify" in command
            else "sessions-verify"
            if "harness verify-sessions" in command
            else "plugins-verify"
        )
        self.s["effects"].append([kind, alias])
        if kind == "pre-verify":
            assert alias == "gw" and self.s["new"] in command
            assert command.index("_read_schedule_rows") < command.index("worktree add")
            assert command.index("worktree add") < command.index("cli.main")
            fresh = [k for k, _ in self.s["effects"][self.s["run_started_at"] :]]
            assert "stop" not in fresh, "checked after a service stopped"
            code, lines = self.s["stored_schedules"]
            for line in [*lines, f"VERIFY_RC={code}"]:
                emit.append(line)
            return 0
        assert kind != "schedules-verify" or "--no-notify" in command
        if rc := self._failure(kind, alias):
            emit.append(f"RED the {kind} detail from {alias}")
        return rc


def _barrier_participant(alias: str, command: str) -> tuple[str, str] | None:
    if "meiva-prestage" in command:
        return "prestage", alias
    if 'meiva" stop' in command:
        return "stop", alias
    if "--detach" in command:
        return "switch", alias
    if "launchctl bootstrap" in command or 'meiva" start' in command:
        return "start", alias
    if "packages refresh" in command:
        return "refresh", alias
    return None


def _wait_barrier(path: Path, alias: str, command: str) -> str | None:
    matched = _barrier_participant(alias, command)
    if matched is None:
        return None
    wave, participant = matched
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with path.open(encoding="utf-8") as handle:
            barriers: dict[str, list[str]] = json.load(handle).get("barriers", {})
    expected = barriers.get(wave)
    if not expected or participant not in expected:
        return None
    barrier_dir = path.parent / f"barrier-{wave}"
    barrier_dir.mkdir(exist_ok=True)
    (barrier_dir / participant).write_text("arrived", encoding="utf-8")
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if all((barrier_dir / member).exists() for member in expected):
            return None
        time.sleep(0.005)
    missing = [member for member in expected if not (barrier_dir / member).exists()]
    return f"{wave} wave did not run concurrently; {participant} waited on {missing}"


def _stop_guard(path: Path, alias: str, command: str) -> int:
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with path.open(encoding="utf-8") as handle:
            state: State = json.load(handle)
        state["commands"].append([alias, command])
        with path.open("w", encoding="utf-8") as handle:
            json.dump(state, handle)
    if "FLEET_STOP_GUARD_CASE" in os.environ:
        os.execv(  # noqa: S606 — fixed repository test entry
            sys.executable, [sys.executable, "cli/tests/fleet_update/test_fleet_update_gates.py"]
        )
    ready = f"FLEET_STOP_GUARD={state['new']}"
    print(ready, flush=True)
    for check, request in enumerate(sys.stdin, start=1):
        assert request == "check\n", "unknown stop admission request"
        if check == 2 and (rc := state["fail"].get(f"stop-guard-after-runners|{alias}")):
            print("stop admission connection closed", flush=True)
            return int(rc)
        print(ready, flush=True)
    return 0


def main(argv: list[str]) -> int:
    alias, command = argv[-2], argv[-1]
    path = Path(os.environ["FLEET_CLUSTER_STATE"])
    if '"$W" stop-guard ' in command:
        return _stop_guard(path, alias, command)
    stdin = sys.stdin.buffer.read().decode("utf-8")
    barrier_violation = _wait_barrier(path, alias, command)
    emitted: list[str] = []
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with path.open(encoding="utf-8") as handle:
            state: State = json.load(handle)
        if barrier_violation is not None:
            state["violations"].append(f"{alias}: {barrier_violation}")
            emitted.append(f"VIOLATION {barrier_violation}")
            rc = 99
        else:
            try:
                rc = Sim(state).handle(alias, command, stdin, emitted)
            except AssertionError as violation:
                state["violations"].append(f"{alias}: {violation}")
                emitted.append(f"VIOLATION {violation}")
                rc = 99
        with path.open("w", encoding="utf-8") as handle:
            json.dump(state, handle)
    sys.stdout.buffer.write("".join(f"{line}\n" for line in emitted).encode("utf-8"))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
