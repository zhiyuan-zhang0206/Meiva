# meiva:note
# The steps `meiva/boot.py` takes after its plans: the installed-state steps, the missing-name
# answer, and the launched context. The plans themselves are tables in
# `tests/components/meiva/sdk/sdk_surface/tests/test_identity_plan.py`; these tests drive the steps over a real slot value.
from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from base.paths.tests.homes import unit_home as unit_home
from meiva import boot
from meiva.sdk_surface import install, process_context
from meiva.sdk_surface.installation import Installation, Loading, installed, slot
from meiva.sdk_surface.pure.plans.load_plan import LoadStep
from meiva.sdk_surface.tests.installation_holder import held_installation
from meiva.support.sdk.tests.sampling_owners import fixed_sampling_owner
from tests.components.meiva.sdk.tests.bootstrap.probe_runner import run_probe


# meiva:note
@pytest.mark.parametrize("step", [LoadStep.BIND_CATALOG, LoadStep.NOTHING])
def test_steps_that_change_nothing_leave_the_slot_as_it_was(step: LoadStep) -> None:
    held = Installation.bare(sampling=fixed_sampling_owner())
    with held_installation(held):
        boot.settle_installed(step)
        assert slot() is held


def test_the_recorded_failure_step_raises_the_recorded_failure() -> None:
    failure = RuntimeError("SDK load failed earlier")
    with held_installation(Loading(failure=failure)), pytest.raises(RuntimeError) as caught:
        boot.settle_installed(LoadStep.RAISE_FAILURE)
    assert caught.value is failure


def test_a_surface_load_is_not_a_step_that_settles_an_installed_state() -> None:
    with pytest.raises(ValueError, match="needs its owners"):
        boot.settle_installed(LoadStep.LOAD_SURFACE)


def test_a_private_name_never_loads_plugins() -> None:
    assert boot.maybe_load_plugins_for_missing("_private") is False


def test_a_missing_name_after_a_recorded_failure_raises_it() -> None:
    failure = RuntimeError("SDK load failed earlier")
    with held_installation(Loading(failure=failure)), pytest.raises(RuntimeError) as caught:
        boot.maybe_load_plugins_for_missing("memory")
    assert caught.value is failure


def test_a_missing_name_on_an_installed_process_loads_nothing() -> None:
    with held_installation(Installation.bare(sampling=fixed_sampling_owner())):
        assert boot.maybe_load_plugins_for_missing("memory") is False


# meiva:note
# A launched process reads its launch facts, never a setting: the clock follows the system zone
# (`TZ`), and the machine is the node its launcher states.
def test_a_launched_context_takes_the_system_zone_and_the_stated_node() -> None:
    launched = boot.launched_context(
        env={
            "MEIVA_AGENT_ID": "7",
            "MEIVA_MACHINE_NAME": "node-a",
            "TZ": "Asia/Tokyo",
        }
    )
    assert launched is not None
    try:
        clock = launched.require_clock()
        assert (clock.timezone, clock.authoritative_timezone) == ("Asia/Tokyo", "Asia/Tokyo")
        assert launched.require_machine().name() == "node-a"
    finally:
        launched.clients.close()


# meiva:note
# A launched script's context carries the same values, with a plain generator (nothing it draws
# is a secret), and the SDK's sampling owner is built over that same generator, so the process has
# one.
def test_a_launched_context_carries_the_homes_and_the_generator_its_sampling_owner_uses(
    unit_home: Path,
) -> None:
    host_home = unit_home / "node"
    meiva_home = unit_home / "data"
    env = {
        "MEIVA_AGENT_ID": "7",
        "MEIVA_NODE_HOME": str(host_home),
        "MEIVA_HOME": str(meiva_home),
    }
    context = boot.launched_context(env=env)
    assert context is not None
    assert context.require_user_home() == Path.home()
    assert context.host_home == host_home
    assert context.require_meiva_home() == meiva_home
    assert context.require_environ() == env
    assert not isinstance(context.require_rng(), random.SystemRandom)

    previous = process_context.unbind_context()
    try:
        boot.ensure_sdk_surface_installed(
            context=context,
            clients=context.clients,
        )
        installation = installed()
        assert installation is not None
        assert installation.sampling.rng is context.require_rng()
    finally:
        install.uninstall()
        process_context.unbind_context()
        if previous is not None:
            process_context.bind_context(previous)


# meiva:note
# `import meiva` must stay off the Redis, Postgres and full-configuration stacks, and a launched
# script's context is built there, so building it with a lite configuration loads none of them.
# Only a fresh interpreter shows what a build pulled in.
def test_building_a_launched_context_loads_no_redis_or_full_configuration(
    tmp_path: Path,
) -> None:
    proc = run_probe(
        "launched_context_stays_cold",
        env={"MEIVA_HOME": str(tmp_path), "MEIVA_PROCESS_PROFILE": "agent"},
    )

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
        "loaded": [],
    }


# meiva:note
# A process its launcher delivered no settings to reads each agent setting's code default: a value
# in the home's `.env` does not reach it.
def test_default_fields_are_the_code_defaults_whatever_the_home_env_says(unit_home: Path) -> None:
    from base.host.env.agent_slices import CHILD_SETTING_NAMES

    (unit_home / ".env").write_text(
        "MEIVA_EXEC_OUTPUT_MAX_CHARS=7\nMEIVA_MESSAGE_TIMESTAMPS=false\n", encoding="utf-8"
    )
    fields = boot.default_fields()
    assert set(fields.values) == set(CHILD_SETTING_NAMES)
    assert fields.service_field_value("exec_output_max_chars") != 7
    assert fields.service_field_value("message_timestamps") is True
