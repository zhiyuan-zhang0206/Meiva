from __future__ import annotations

from services.agent_runner.host_deploy import parse_launchctl_arguments


def test_parse_launchctl_arguments_reads_only_the_loaded_arguments_block() -> None:
    printed = (
        "gui/501/io.meiva.host.mini = {\n\tactive count = 1\n\tstate = running\n\n"
        "\tprogram = /py\n\targuments = {\n\t\t/py\n\t\t/h/bin/node_entry.py\n"
        "\t\t--browser-origin\n\t\thttp://localhost:8290\n\t}\n\n"
        "\tenvironment = {\n\t\tMEIVA_HOME => /h\n\t}\n}\n"
    )
    assert parse_launchctl_arguments(printed) == (
        "/py",
        "/h/bin/node_entry.py",
        "--browser-origin",
        "http://localhost:8290",
    )
    assert parse_launchctl_arguments("gui/501/x = {\n\tstate = waiting\n}\n") is None
