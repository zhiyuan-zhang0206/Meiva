import os
from pathlib import Path

from base.host.env.agent_env import (
    AGENT_ID_ENV,
    HOST_SCHEDULE_SDK_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    LEGACY_OWNER_SCHEDULE_SDK_SOCKET_ENV,
    LEGACY_OWNER_SDK_SOCKET_ENV,
    TEMP_DIR_KEYS,
    host_schedule_sdk_socket_from,
    host_sdk_socket_from,
    temp_dir_of,
)
from base.native_process.root_control import client


def test_the_lifecycle_caller_block_reads_the_agent_id_from_the_launch_key() -> None:
    assert client.caller_identity({AGENT_ID_ENV: "7"}, pid=os.getpid())["agent_id"] == "7"


# meiva:note
# The POSIX fallback `temp_dir_of` returns when the dict names no temp key, written once so the cases
# below read as cases rather than as three copies of the same path.
FALLBACK = Path("/tmp")  # noqa: S108


def test_the_temp_root_is_the_first_temp_key_the_dict_names() -> None:
    assert TEMP_DIR_KEYS[0] == "TMPDIR"
    assert temp_dir_of({"TMPDIR": "/var/folders/x", "TEMP": "/elsewhere"}) == Path("/var/folders/x")
    assert temp_dir_of({"TEMP": "/elsewhere"}) == Path("/elsewhere")
    assert temp_dir_of({}) == FALLBACK


def test_a_temp_key_holding_nothing_names_no_directory() -> None:
    assert temp_dir_of({"TMPDIR": ""}) == FALLBACK


def test_host_sdk_socket_reads_new_env_with_legacy_fallback() -> None:
    assert host_sdk_socket_from({}) is None
    assert host_sdk_socket_from({HOST_SDK_SOCKET_ENV: ""}) is None
    assert (
        host_sdk_socket_from({LEGACY_OWNER_SDK_SOCKET_ENV: "/var/run/old.sock"})
        == "/var/run/old.sock"
    )
    assert (
        host_sdk_socket_from(
            {
                HOST_SDK_SOCKET_ENV: "/var/run/new.sock",
                LEGACY_OWNER_SDK_SOCKET_ENV: "/var/run/old.sock",
            }
        )
        == "/var/run/new.sock"
    )
    assert host_schedule_sdk_socket_from({}) is None
    assert host_schedule_sdk_socket_from({HOST_SCHEDULE_SDK_SOCKET_ENV: ""}) == ""
    assert (
        host_schedule_sdk_socket_from(
            {LEGACY_OWNER_SCHEDULE_SDK_SOCKET_ENV: "/var/run/old-sched.sock"}
        )
        == "/var/run/old-sched.sock"
    )
    assert (
        host_schedule_sdk_socket_from(
            {
                HOST_SCHEDULE_SDK_SOCKET_ENV: "/var/run/new-sched.sock",
                LEGACY_OWNER_SCHEDULE_SDK_SOCKET_ENV: "/var/run/old-sched.sock",
            }
        )
        == "/var/run/new-sched.sock"
    )
