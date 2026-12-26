from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from base.clock import Clock
from base.host.boundary.options import options
from meiva_meta_harness.cli.database.runtime import runtime_of
from meiva_meta_harness.desktop.permissions_helper import onboarding, update_helper
from meiva_meta_harness.desktop.permissions_helper.onboarding import GateHost
from meiva_meta_harness.host.permissions_helper.grants import checklist
from meiva_meta_harness.host.permissions_helper.grants.gate import GateReport, GateState


# meiva:note
# The `meiva permissions` verbs for this invocation. The host the gate runs on is described from the
# invocation's own facts (the home, the account home, the environment the configuration reads now,
# and the helper the platform decided); `restart-helper` prints a sentence and needs none of them.
@dataclass(frozen=True)
class _Verb:
    permissions_cmd: str


@dataclass(frozen=True)
class _JsonOptions:
    json: bool


@dataclass(frozen=True)
class _OnboardOptions:
    json: bool
    timeout: float | None


class _UpdateHelper(Protocol):
    def __call__(
        self, *, home: Path, host_home: Path, allow_provision: bool, as_json: bool
    ) -> int: ...


def run(args: argparse.Namespace, *, update: _UpdateHelper = update_helper) -> int:
    verb = options(args, _Verb).permissions_cmd
    if verb == "restart-helper":
        print(onboarding.restart_helper())
        return 0
    runtime = runtime_of(args)
    if verb == "update-helper":
        return update(
            home=runtime.home,
            host_home=runtime.host_home,
            allow_provision=True,
            as_json=options(args, _JsonOptions).json,
        )
    host = onboarding.gate_host(
        python=runtime.host.platform.executable,
        home=runtime.home,
        user_home=runtime.session.user_home,
        environ=runtime.host.environ,
        helper=runtime.helper,
        timers=runtime.timers,
    )
    return dispatch(args, host=host, clock=runtime.clock, run_id=runtime.new_id())


def dispatch(args: argparse.Namespace, *, host: GateHost, clock: Clock, run_id: str) -> int:
    verb = options(args, _Verb).permissions_cmd
    if verb == "status":
        return _report(
            onboarding.check(host=host, now=clock.now(), run_id=run_id),
            as_json=options(args, _JsonOptions).json,
        )
    if verb == "onboard":
        onboard = options(args, _OnboardOptions)
        return _report(
            onboarding.onboard(
                host=host,
                clock=clock,
                run_id=run_id,
                automatic=False,
                # meiva:note
                # The parser cannot give `--timeout` a default: importing the onboarding module
                # there would load the desktop permissions helper into every `meiva` invocation,
                # so an unset flag parses to None and this handler applies the onboarding default.
                timeout_s=(
                    onboarding.REQUEST_TIMEOUT_S if onboard.timeout is None else onboard.timeout
                ),
                progress=sys.stderr,
            ),
            as_json=onboard.json,
        )
    if verb == "defer":
        onboarding.defer(host=host, now=clock.now())
        print(
            "Recorded. Nothing is granted by this: the host stays in its limited state and"
            " the next start asks again."
        )
        return 0
    raise SystemExit(f"unknown permissions verb {verb!r}")


def _report(report: GateReport, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(checklist.payload(report), indent=2))
    else:
        print(checklist.render_text(report))
    return 0 if report.complete or report.state is GateState.NOT_APPLICABLE else 1
