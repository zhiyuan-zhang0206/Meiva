from __future__ import annotations

import argparse
import os
import random
import subprocess
import sys
from functools import partial
from pathlib import Path

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.config.domains.services.settings import ServiceSettings
from base.host.boundary.options import attribute
from base.host.env.boot_actions import boot_process_environment
from base.host.system.hostport import Host
from base.paths import meiva_home
from base.sessions.helperproc import helper_client
from services.desktop.permissions_helper import lifecycle
from services.desktop.permissions_helper.launchd_job import LaunchdFacts, helper_job_label

APPLE_EVENTS_ENTITLEMENT = "com.apple.security.automation.apple-events"


def readback_failure(what: str, returncode: int, text: str, expected: str) -> str | None:
    """Why a `codesign -d` readback does not show `expected`, or None when it does."""
    if returncode != 0:
        return f"{what} readback failed: {text[:500]}"
    if expected not in text:
        return f"{what} readback has no {expected!r}: {text[:500]}"
    return None


def _codesign_readback(*args: str) -> tuple[int, str]:
    result = subprocess.run(  # noqa: S603 - fixed argv, macOS tool
        ["codesign", *args], capture_output=True, check=False, text=True
    )
    return result.returncode, (result.stdout or "") + (result.stderr or "")


# meiva:note
# Read the designated requirement and the entitlement back through the real `codesign`.
#
# A certificate-signed helper names its certificate in the designated requirement,
# so the requirement survives a rebuild; a code hash there would mean the build
# fell back to an ad-hoc signature. A self-signed certificate anchors itself, so
# the requirement reads `certificate root = H"..."` -- there is no separate leaf.
# The entitlement must land in the signature, not only on the command line.
def verify_signature(app: Path) -> None:
    returncode, dr_text = _codesign_readback("-d", "-r-", str(app))
    print(f"DR readback: {dr_text[:500]}")
    problem = readback_failure(
        "designated requirement", returncode, dr_text, 'certificate root = H"'
    )
    if problem is None:
        returncode, ent_text = _codesign_readback("-d", "--entitlements", ":-", str(app))
        problem = readback_failure("entitlements", returncode, ent_text, APPLE_EVENTS_ENTITLEMENT)
    if problem is not None:
        raise SystemExit(problem)


# meiva:note
# The world this smoke run builds and installs in, read once by the entry: the home the
# environment names, the account's launchd facts, the real command runner, timers and clock,
# and the operating system's random generator.
def install_env() -> lifecycle.InstallEnv:
    home = meiva_home()
    host = Host.system(environ=os.environ)
    build = lifecycle.BuildEnv(
        home=home,
        facts=LaunchdFacts.of(host, user_home=Path.home()),
        run=host.run,
        timers=SYSTEM_TIMERS,
        clock=Clock(
            ClockConfig("UTC", None, message_timestamp_weekday=False), timers=SYSTEM_TIMERS
        ),
        rng=random.SystemRandom(),
    )
    services = ServiceSettings.from_environment(boot_process_environment(home))
    return lifecycle.InstallEnv(
        build=build,
        helper_port=services.permissions_helper_port,
        artifact_dir=services.permissions_helper_artifact_dir,
    )


def load_and_ping(app: Path, env: lifecycle.InstallEnv) -> None:
    """Bootstrap the helper under launchd and ping it.

    A bootstrap failure intentionally fails the lane: the hosted runner's user launchd chain is
    part of the production contract being tested.
    """
    helper = partial(helper_client, home=env.build.home, port=env.helper_port)
    lifecycle.install_and_load(app, rebuilt=True, helper=helper, env=env)
    if helper().ping()["pong"] is not True:
        raise SystemExit("the helper did not answer the ping")


def run() -> None:
    env = install_env()
    app, _rebuilt = lifecycle.build_and_sign(destination=None, env=env.build)
    verify_signature(app)
    load_and_ping(app, env)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Build, sign with the fixed identity, launch and ping the real permissions helper."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="build, sign, read back, launch and ping")
    commands.add_parser("label", help="print the launchd label of the helper job")
    commands.add_parser("converge", help="build, sign, install and load the helper")
    command = attribute(parser.parse_args(argv), "command", str)
    if command == "label":
        print(helper_job_label(meiva_home()))
    elif command == "converge":
        env = install_env()
        lifecycle.converge(
            helper=partial(helper_client, home=env.build.home, port=env.helper_port), env=env
        )
    else:
        run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
