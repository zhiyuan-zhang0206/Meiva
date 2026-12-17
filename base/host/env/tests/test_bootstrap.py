# meiva:note
# Tests for base/host/env/bootstrap.py: the launch facts read before Settings exists.
#
# Everything the module reads is a value the test passes: the environment is a dict and the
# `.env` a mapping.


import json

import pytest

from base.host.env import bootstrap
from base.host.env.boot_policy import serve_flag


def test_config_source_is_local_when_serve_gateway_env_true() -> None:
    assert bootstrap.config_source_is_local({"MEIVA_MACHINE_SERVE_GATEWAY": "true"}, env_file={})


def test_config_source_is_remote_for_pure_runner() -> None:
    assert not bootstrap.config_source_is_local(
        {"MEIVA_MACHINE_SERVE_GATEWAY": "false"}, env_file={}
    )
    assert not bootstrap.config_source_is_local({}, env_file={})  # absent = pure runner


def test_config_source_reads_the_env_file_when_env_is_unset() -> None:
    # meiva:note
    # env unset -> the home's `.env` decides.
    assert bootstrap.config_source_is_local({}, env_file={"MEIVA_MACHINE_SERVE_GATEWAY": "true"})
    assert not bootstrap.config_source_is_local(
        {}, env_file={"MEIVA_MACHINE_SERVE_GATEWAY": "false"}
    )
    assert not bootstrap.config_source_is_local({}, env_file={"machine_serve_gateway": "true"})


def test_a_blank_env_value_defers_to_the_env_file() -> None:
    assert bootstrap.config_source_is_local(
        {"MEIVA_MACHINE_SERVE_GATEWAY": "  "}, env_file={"MEIVA_MACHINE_SERVE_GATEWAY": "yes"}
    )


def test_config_source_env_wins_over_the_env_file() -> None:
    assert not bootstrap.config_source_is_local(
        {"MEIVA_MACHINE_SERVE_GATEWAY": "false"}, env_file={"MEIVA_MACHINE_SERVE_GATEWAY": "true"}
    )


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "on"])
def test_serve_flag_truthy_spellings(raw: str) -> None:
    assert serve_flag("MEIVA_MACHINE_SERVE_GATEWAY", {"MEIVA_MACHINE_SERVE_GATEWAY": raw}, {})


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", "maybe"])
def test_serve_flag_other_spellings_resolve_false(raw: str) -> None:
    # meiva:note
    # A malformed value resolves False here; the real resolver raises on it loudly later.
    assert not serve_flag("MEIVA_MACHINE_SERVE_GATEWAY", {"MEIVA_MACHINE_SERVE_GATEWAY": raw}, {})


def test_launcher_context_is_the_live_profile_or_the_recorded_one() -> None:
    assert bootstrap.launcher_context({}) is None
    assert bootstrap.launcher_context({"MEIVA_PROCESS_PROFILE": "agent"}) == "agent"
    recorded = {bootstrap.LAUNCHER_PROFILE_ENV_KEY: "runner"}
    assert bootstrap.launcher_context(recorded) == "runner"
    live_first = {"MEIVA_PROCESS_PROFILE": "agent", **recorded}
    assert bootstrap.launcher_context(live_first) == "agent"
    assert bootstrap.launcher_context({"MEIVA_PROCESS_PROFILE": ""}) is None


@pytest.mark.parametrize(
    "env",
    [
        {"MEIVA_PROCESS_PROFILE": "agnet"},
        {bootstrap.LAUNCHER_PROFILE_ENV_KEY: "Runner"},
    ],
)
def test_a_launcher_profile_outside_the_vocabulary_is_refused_before_a_credential_branch(
    env: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="not a known process profile"):
        bootstrap.launcher_context(env)
    with pytest.raises(ValueError, match="not a known process profile"):
        bootstrap.launch_facts(env, env_file={})


def test_plugin_cluster_config_values_pick_one_plugin_out_of_the_packet() -> None:
    from base.host.env.registry import PLUGIN_CLUSTER_CONFIG_ENV

    packet = json.dumps({"fleet": {"cadence": "daily"}})
    env = {PLUGIN_CLUSTER_CONFIG_ENV: packet}
    assert bootstrap.cluster_plugin_config_values(env, "fleet") == {"cadence": "daily"}
    assert bootstrap.cluster_plugin_config_values(env, "other") is None
    assert bootstrap.cluster_plugin_config_values({}, "fleet") is None


@pytest.mark.parametrize("packet", ["[]", json.dumps({"fleet": []})])
def test_plugin_cluster_config_values_refuse_a_non_object(packet: str) -> None:
    from base.host.env.registry import PLUGIN_CLUSTER_CONFIG_ENV

    with pytest.raises(TypeError, match="JSON object"):
        bootstrap.cluster_plugin_config_values({PLUGIN_CLUSTER_CONFIG_ENV: packet}, "fleet")


def test_service_plugin_config_packet_is_the_launchers_env_value() -> None:
    from base.host.env.registry import SERVICE_PLUGIN_CONFIG_ENV

    assert bootstrap.service_plugin_config_packet({SERVICE_PLUGIN_CONFIG_ENV: "{}"}) == "{}"
    assert bootstrap.service_plugin_config_packet({}) is None
