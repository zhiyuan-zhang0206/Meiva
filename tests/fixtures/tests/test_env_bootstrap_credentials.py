# meiva:note
# The suite must not inherit the credentials of the process that started it: on a developer's
# box a launcher and the operator's login shell both deliver real ones, CI delivers none, so a
# test that reads one asserts a different world depending on where it ran. The snapshot check
# is the part that covers the FUTURE — a credential nobody has decided about reddens here,
# with its name, instead of turning two unrelated tests red on one machine (#5532).

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from base.host.proc import run_bounded
from tests.fixtures import env_bootstrap

_PROBE = Path(__file__).with_name("child_env_bootstrap_credentials.py")

# meiva:note
# One name per delivery path the block under test claims: the launcher's machine token, the
# provisioning token, the .env credentials the login shell exports, and the marker that
# selects the launcher's profile.
_INVENTED_NAMES = (
    "MEIVA_ALERTS_WEBHOOK_TOKEN",
    "MEIVA_API_TOKEN",
    "MEIVA_CF_API_TOKEN",
    "MEIVA_CLUSTER_SECRET",
    "MEIVA_FEISHU_APP_SECRET",
    "MEIVA_HARNESS_HANDLE",
    "MEIVA_PROCESS_PROFILE",
)


# meiva:note
# On a machine that carries no such variable (CI) the snapshot is empty and this passes
# vacuously - which is the point: the leak only exists where a launcher delivered one, and
# that is the machine the suite used to fail on (#5532). The child-process test below is the
# half that runs everywhere.
def test_no_ambient_credential_value_survives_the_bootstrap() -> None:
    survived = env_bootstrap.survived_credential_names()
    # meiva:note
    # The length, not the value: it is the one number that tells a reader whether the launcher's
    # secret survived or the suite's own sentinel did, and it leaks nothing.
    described = ", ".join(f"{name} (len {len(os.environ.get(name, ''))})" for name in survived)
    assert not survived, (
        f"these credentials still hold the value the launching process gave this run: {described}. "
        "Decide each one in tests/fixtures/env_bootstrap.py: pop it (absent is the state CI runs "
        "in), replace it with the sentinel the suite needs, or - when a lane hands it to the whole "
        "job on purpose - replace it in the environment as well, so a settings refresh reproduces "
        "the sentinel rather than the job's secret."
    )


def test_the_developer_timezone_does_not_survive_the_bootstrap() -> None:
    name = "MEIVA_TIMEZONE"
    result = run_bounded(
        [sys.executable, str(_PROBE), name],
        env={**os.environ, name: "America/Los_Angeles"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["outcome"] == {name: "absent"}


# meiva:note
# The delivered-login marker is not a credential and has its own reason to go (see the
# `GENERATION_ENV` note in the bootstrap): a launcher's marker makes the delivery pass under
# test delete a process global, which reds `base/tests/test_delivery.py` on a dev box only.
def test_the_delivered_login_marker_does_not_survive_the_bootstrap() -> None:
    assert "MEIVA_DB_GENERATION" not in os.environ


# meiva:note
# The two FALSE cases are why this is a test: a token budget (`..._TOKENS`) and a path TO a
# credential (`..._CREDENTIALS_FILE`) must not be swept in, or a stray one on a developer's
# box arrives as noise and the whole check gets ignored. `DEEPSEEK_API_KEY` is the provider
# key `_TEST_PROVIDER_KEY_ENVS` handles; it is not MEIVA_'s to scrub, so it is not ours.
@pytest.mark.parametrize(
    ("name", "is_credential"),
    [
        ("MEIVA_API_TOKEN", True),
        ("MEIVA_ALERTS_WEBHOOK_TOKEN", True),
        ("MEIVA_CLUSTER_SECRET", True),
        ("MEIVA_FEISHU_APP_SECRET", True),
        ("MEIVA_DB_CAPABILITY_KEY", True),
        ("MEIVA_REDIS_ADMIN_PASSWORD", True),
        ("MEIVA_PROCESS_PROFILE", True),
        ("MEIVA_HARNESS_HANDLE", True),
        ("MEIVA_REPLY_SUGGESTION_MAX_INPUT_TOKENS", False),
        ("DEEPSEEK_API_KEY", False),
        ("MEIVA_GATEWAY_URL", False),
    ],
)
def test_only_a_whole_name_element_makes_a_credential(name: str, is_credential: bool) -> None:
    assert env_bootstrap.is_credential_name(name) is is_credential


# meiva:note
# The deterministic half: a child that really does arrive carrying these values imports the
# bootstrap and comes back without them, so the check has teeth on CI too. `replaced` is a
# pass as well as `absent`: what must not survive is the value this process brought.
def test_a_leaked_credential_does_not_survive_the_bootstrap() -> None:
    env = {**os.environ, **{name: "invented-" + name for name in _INVENTED_NAMES}}
    result = run_bounded(
        [sys.executable, str(_PROBE), *_INVENTED_NAMES],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    outcome = report["outcome"]
    assert set(outcome) == set(_INVENTED_NAMES), report
    # meiva:note
    # `absent` would also be the report of a child that never carried the value, so the
    # snapshot the bootstrap took has to show it arrived — otherwise this test passes
    # vacuously the day the environment plumbing breaks.
    missing = sorted(set(_INVENTED_NAMES) - set(report["seen"]))
    assert not missing, f"the child never carried these values: {missing}"
    leaked = sorted(name for name, state in outcome.items() if state == "LEAKED")
    assert not leaked, f"the bootstrap handed these straight through: {leaked}"
    assert report["survived"] == [], report


# meiva:note
# The sharded shape (#5532, shard 5/8): `xdist` workers are children of a controller whose own
# import of the bootstrap already cleaned the environment, so a worker arrives carrying this
# suite's sentinels. A child in that state must report nothing survived - the sentinel is the
# state the run is supposed to have, and a check that calls it a launcher secret fails exactly
# where the suite is most isolated.
def test_a_child_that_arrives_with_the_suites_sentinels_reports_no_survivor() -> None:
    env = {**os.environ, **env_bootstrap.SENTINELS}
    result = run_bounded(
        [sys.executable, str(_PROBE), *env_bootstrap.SENTINELS],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["survived"] == [], report
    assert set(report["outcome"].values()) == {"replaced"}, report


def test_identity_markers_are_scrubbed_but_a_child_can_supply_its_own_handle() -> None:
    names = ("MEIVA_AGENT_ID", "MEIVA_HARNESS_HANDLE")
    result = run_bounded(
        [sys.executable, str(_PROBE), *names, "--inject-harness"],
        env={**os.environ, **{name: "invented-" + name for name in names}},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["outcome"] == dict.fromkeys(names, "absent")
    assert report["injected_harness_error"] == "HarnessAttachError"


# meiva:note
# A Claude Code session hides every host `MEIVA_*` key it may not see by blanking it, and a test
# run started from that session's shell must read those blanks as unset, the way the config boot
# does for a harness child; a blank `MEIVA_TIMEZONE` used to fail every test's config parse
# (task #7450).
def test_a_harness_shells_blanked_keys_are_unset_for_the_suite() -> None:
    names = ("MEIVA_TIMEZONE", "MEIVA_INVENTED_BLANKED_KNOB")
    result = run_bounded(
        [sys.executable, str(_PROBE), *names],
        env={**os.environ, **dict.fromkeys(names, ""), "MEIVA_HARNESS_HANDLE": "invented-handle"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["outcome"] == dict.fromkeys(names, "absent")
