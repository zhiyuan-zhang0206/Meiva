from base.host.env.agent_env import (
    HOST_SCHEDULE_SDK_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    host_schedule_sdk_socket_from,
    host_sdk_socket_from,
)


def test_host_sdk_socket_reads_only_host_env() -> None:
    assert host_sdk_socket_from({}) is None
    assert host_sdk_socket_from({HOST_SDK_SOCKET_ENV: ""}) is None
    assert host_sdk_socket_from({HOST_SDK_SOCKET_ENV: "/var/run/new.sock"}) == "/var/run/new.sock"
    assert host_schedule_sdk_socket_from({}) is None
    assert host_schedule_sdk_socket_from({HOST_SCHEDULE_SDK_SOCKET_ENV: ""}) == ""
    assert (
        host_schedule_sdk_socket_from({HOST_SCHEDULE_SDK_SOCKET_ENV: "/var/run/new-sched.sock"})
        == "/var/run/new-sched.sock"
    )
