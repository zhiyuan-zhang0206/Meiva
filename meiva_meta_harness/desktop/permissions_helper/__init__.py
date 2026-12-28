"""Guarded entry points for the macOS permissions helper."""

from __future__ import annotations

import json
import os
import random
import sys
from dataclasses import asdict
from functools import partial
from pathlib import Path

import psutil

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.atomic_io import write_text_atomic
from base.host.env.port_table import FIXED_PORTS
from base.host.system.hostport import Host
from base.paths.home import user_home
from base.paths.scratch import SYSTEM_SCRATCH, ScratchSpace
from meiva_meta_harness.desktop.permissions_helper import lifecycle
from meiva_meta_harness.desktop.permissions_helper.launchd_job import LaunchdFacts
from meiva_meta_harness.desktop.permissions_helper.lifecycle import InstallEnv
from meiva_meta_harness.host.permissions_helper.client import HelperFactory, helper_client


def converge(*, helper: HelperFactory, env: InstallEnv) -> None:
    """Build, sign and load without retiring an existing job."""
    lifecycle.converge(helper=helper, env=env)


def _caller_pids() -> frozenset[int]:
    caller = psutil.Process()
    return frozenset((caller.pid, *(parent.pid for parent in caller.parents())))


def update_helper(
    *, home: Path, host_home: Path, allow_provision: bool, as_json: bool, out: Path | None = None
) -> int:
    """Bind the native effects once for both the CLI and the target release."""
    try:
        host = Host.system(environ=os.environ)
        build = lifecycle.BuildEnv(
            home=home,
            host_home=host_home,
            facts=LaunchdFacts.of(host, user_home=user_home()),
            run=host.run,
            timers=SYSTEM_TIMERS,
            clock=Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS),
            rng=random.SystemRandom(),
            caller_pids=_caller_pids,
        )
        port = FIXED_PORTS["permissions_helper"]
    except Exception as exc:
        return _report_error(exc, as_json=as_json, out=out)
    return report_update(
        helper=partial(helper_client, home=home, port=port),
        env=InstallEnv(build=build, helper_port=port, artifact_dir=None),
        scratch=SYSTEM_SCRATCH,
        allow_provision=allow_provision,
        as_json=as_json,
        out=out,
    )


def report_update(
    *,
    helper: HelperFactory,
    env: InstallEnv,
    scratch: ScratchSpace,
    allow_provision: bool,
    as_json: bool,
    out: Path | None = None,
) -> int:
    try:
        result = lifecycle.reconcile_helper(
            helper=helper, env=env, scratch=scratch, allow_provision=allow_provision
        )
    except Exception as exc:
        return _report_error(exc, as_json=as_json, out=out)
    if out is not None or as_json:
        _write_result(asdict(result), out)
    else:
        line = f"permissions-helper: {result.status}"
        if result.source_hash:
            line += f" ({result.source_hash[:12]})"
        if result.dr_preserved:
            line += ", designated requirement preserved"
        elif result.dr_preserved is False:
            line += ", new signing identity; check macOS grants"
        _ = sys.stdout.write(line + "\n")
    return 0


def _report_error(exc: Exception, *, as_json: bool, out: Path | None) -> int:
    if out is not None or as_json:
        _write_result({"status": "error", "error": str(exc)}, out)
    else:
        _ = sys.stderr.write(f"permissions-helper: {exc}\n")
    return 1


def _write_result(payload: object, out: Path | None) -> None:
    body = json.dumps(payload) + "\n"
    if out is None:
        _ = sys.stdout.write(body)
    else:
        write_text_atomic(out, body, encoding="utf-8", mode=0o600)
