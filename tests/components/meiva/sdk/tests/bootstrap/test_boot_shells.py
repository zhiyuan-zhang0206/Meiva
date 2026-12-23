# meiva:note
# The steps `meiva/boot.py` takes after its plans: the installed-state steps, the missing-name
# answer, and the launched context. The plans themselves are tables in
# `meiva/sdk_surface/tests/test_identity_plan.py`; these tests drive the steps over a real slot value.
from __future__ import annotations

import random
from pathlib import Path

from base.paths.tests.homes import unit_home as unit_home
from meiva import boot
from meiva.support.context.tests.agents import agent_uuid


# meiva:note
# A launched process reads its launch facts, never a setting: the clock follows the system zone
# (`TZ`), and the machine is the node its launcher states.
def test_a_launched_context_takes_the_system_zone_and_the_stated_node() -> None:
    launched = boot.launched_context(
        env={
            "MEIVA_AGENT_ID": str(agent_uuid(7)),
            "MEIVA_MACHINE_NAME": "node-a",
            "TZ": "Asia/Tokyo",
        }
    )
    assert launched is not None
    try:
        clock = launched.require_clock()
        assert (clock.timezone, clock.authoritative_timezone) == ("Asia/Tokyo", "Asia/Tokyo")
        assert launched.require_host_identity().name() == "node-a"
    finally:
        launched.clients.close()


# meiva:note
# A launched script's context carries the same values, with a plain generator (nothing it draws
# is a secret).
def test_a_launched_context_carries_the_homes_and_a_plain_generator(unit_home: Path) -> None:
    host_home = unit_home / "node"
    meiva_home = unit_home / "data"
    env = {
        "MEIVA_AGENT_ID": str(agent_uuid(7)),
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


# meiva:note
# A process its launcher delivered no settings to reads each agent setting's code default: a value
# in the home's `.env` does not reach it.
def test_default_fields_are_the_code_defaults_whatever_the_home_env_says(unit_home: Path) -> None:
    from base.host.env.agent_slices import CHILD_SETTING_NAMES

    (unit_home / ".env").write_text(
        "MEIVA_CONTEXT_FILE_MAX_CHARS=7\nMEIVA_MESSAGE_TIMESTAMPS=false\n", encoding="utf-8"
    )
    fields = boot.default_fields()
    assert set(fields.values) == set(CHILD_SETTING_NAMES)
    assert fields.service_field_value("context_file_max_chars") != 7
    assert fields.service_field_value("message_timestamps") is True
