# meiva:link cli/docs/operator-surfaces/public-client-wire.md

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from cli.tests.wire.public_gateway import WIRE_CREDENTIAL, PublicGateway
from cli.tests.wire.public_gateway import wire as wire


def _agent_row(agent_id: int, status: str, machine: str, label: str | None) -> dict[str, object]:
    return {
        "agent_id": agent_id,
        "status": status,
        "machine": machine,
        "label": label,
    }


def test_agents_ls_renders_rows(wire: PublicGateway, capsys: pytest.CaptureFixture[str]) -> None:
    seen = wire.respond(
        "get",
        {
            "agents": [
                {
                    **_agent_row(1, "idling", "runner-a", "alpha"),
                    "workspace": "/runner/local/workspaces/agent-1",
                    "display_to_user": False,
                },
                _agent_row(22, "terminated", "runner-long", None),
            ],
            "next_cursor": None,
        },
    )
    assert wire.run("agents", "ls") == 0
    assert seen == {
        "url": f"{wire.url}/api/agents",
        "params": {"scope": "live", "query": "", "limit": "100"},
        "headers": {"Authorization": f"Bearer {WIRE_CREDENTIAL}"},
        "json": None,
    }
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "id  status      machine      display_to_user  label",
        " 1  idling      runner-a     false            alpha",
        "22  terminated  runner-long  true             ",
    ]
    assert "/runner/local/workspaces" not in out


def test_agents_ls_empty(wire: PublicGateway, capsys: pytest.CaptureFixture[str]) -> None:
    wire.respond("get", {"agents": [], "next_cursor": None})
    assert wire.run("agents", "ls") == 0
    assert "(no agents)" in capsys.readouterr().out


def test_agents_ls_passes_page_arguments_and_prints_cursor(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    wire.respond(
        "get", {"agents": [_agent_row(42, "terminated", "mini", "research")], "next_cursor": 42}
    )
    assert (
        wire.run(
            "agents",
            "ls",
            "--scope",
            "terminated",
            "--query",
            "research",
            "--before-id",
            "99",
            "--limit",
            "1",
        )
        == 0
    )
    assert len(wire.requests) == 1
    assert wire.requests[0]["params"] == {
        "scope": "terminated",
        "query": "research",
        "before_id": "99",
        "limit": "1",
    }
    assert "repeat with --before-id 42" in capsys.readouterr().out


def test_agents_ls_parser_passes_page_arguments(wire: PublicGateway) -> None:
    import argparse

    from cli.commands.agents.parsers import add_agents_parser

    argv = [
        "agents",
        "ls",
        "--scope",
        "terminated",
        "--query",
        "research",
        "--before-id",
        "42",
        "--limit",
        "5",
    ]
    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers())
    args = parser.parse_args(argv)
    assert {
        "scope": args.scope,
        "query": args.query,
        "before_id": args.before_id,
        "limit": args.limit,
    } == {"scope": "terminated", "query": "research", "before_id": 42, "limit": 5}
    wire.respond("get", {"agents": [], "next_cursor": None})
    assert wire.run(*argv) == 0
    assert wire.requests[0]["params"] == {
        "scope": "terminated",
        "query": "research",
        "before_id": "42",
        "limit": "5",
    }


def test_agents_ls_preserves_http_error_behavior(wire: PublicGateway) -> None:
    wire.respond("get", {"detail": "Unauthorized"}, 401)
    assert wire.run("agents", "ls", expect="http", status=401, path="/api/agents") == 0


def test_agents_interrupt_posts_the_message_to_the_interrupt_route(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond("post", {"status": "interrupted"})
    assert wire.run("agents", "interrupt", str(5), "-m", "wait for me") == 0
    assert seen["url"] == f"{wire.url}/api/agents/5/interrupt"
    assert seen["json"] == {"message": "wait for me"}
    assert "agent 5 interrupt: interrupted" in capsys.readouterr().out


def test_agents_interrupt_carries_an_explicit_source(wire: PublicGateway) -> None:
    seen = wire.respond("post", {"status": "not_running"})
    argv = ("agents", "interrupt", "5", "-m", "hello", "--source", "external_agent:claude_code")
    assert wire.run(*argv) == 0
    assert seen["json"] == {"message": "hello", "source": "external_agent:claude_code"}


def test_agents_interrupt_requires_a_nonblank_message(capsys: pytest.CaptureFixture[str]) -> None:
    from cli.parsers import build_parser

    for bad in (
        ["agents", "interrupt", "9"],
        ["agents", "interrupt", "9", "-m", ""],
        ["agents", "interrupt", "9", "--message", "   "],
    ):
        with pytest.raises(SystemExit) as raised:
            build_parser().parse_args(bad)
        assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "the following arguments are required: -m/--message" in err
    assert "--message cannot be empty" in err


def test_agents_restart_posts(wire: PublicGateway, capsys: pytest.CaptureFixture[str]) -> None:
    seen = wire.respond("post", {"status": "enqueued"})
    assert wire.run("agents", "restart", str(9), "-m", "restarting") == 0
    assert seen["url"] == f"{wire.url}/api/agents/9/restart"
    assert seen["json"] == {"message": "restarting"}
    assert "enqueued" in capsys.readouterr().out


def test_agents_restart_posts_config_overlay(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond("post", {"status": "enqueued"})
    assert (
        wire.run(
            "agents",
            "restart",
            str(9),
            "--config",
            '{"llm_model":"gpt-5.6-sol"}',
            "-m",
            "restarting",
        )
        == 0
    )
    assert seen["url"] == f"{wire.url}/api/agents/9/restart"
    assert seen["json"] == {"config_overlay": {"llm_model": "gpt-5.6-sol"}, "message": "restarting"}
    assert "enqueued" in capsys.readouterr().out


def test_agents_restart_prints_the_gateway_rejection(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    wire.respond("post", {"detail": "model is not supported by this harness"}, status=400)
    assert wire.run("agents", "restart", "9", "-m", "switch models") == 1
    assert (
        "restart refused (400): model is not supported by this harness" in capsys.readouterr().err
    )


def test_agents_restart_rejects_non_object_config_json(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond("post", {"status": "enqueued"})
    assert wire.run(mode="restart-invalid-config") == 1
    assert "url" not in seen
    assert "config must be a JSON object" in capsys.readouterr().err


def test_agents_terminate_is_graceful(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond("post", {"status": "enqueued"})
    assert wire.run("agents", "terminate", str(7), "--no-message") == 0
    assert seen["url"] == f"{wire.url}/api/agents/7/terminate"
    assert seen["json"] == {"force": False}
    assert "terminate" in capsys.readouterr().out


def test_agents_terminate_kill_all_shell_sessions_sends_the_option(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond(
        "post", {"status": "enqueued", "shell_sessions": {"when": "at_exit", "killed": []}}
    )
    assert wire.run("agents", "terminate", str(7), "--kill-all-shell-sessions", "--no-message") == 0
    assert seen["url"] == f"{wire.url}/api/agents/7/terminate"
    assert seen["json"] == {"force": False, "kill_all_shell_sessions": True}
    assert "shell sessions are killed when it exits" in capsys.readouterr().out


def test_agents_kill_kill_all_shell_sessions_sends_the_option(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond(
        "post", {"status": "enqueued", "shell_sessions": {"when": "now", "killed": [0, 3]}}
    )
    assert wire.run("agents", "kill", str(7), "--kill-all-shell-sessions", "--no-message") == 0
    assert seen["url"] == f"{wire.url}/api/agents/7/terminate"
    assert seen["json"] == {"force": True, "kill_all_shell_sessions": True}
    assert "killed 2 shell session(s): 0, 3" in capsys.readouterr().out


def test_agents_parser_wires_kill_all_shell_sessions(wire: PublicGateway) -> None:
    wire.respond("post", {"status": "enqueued"})
    for argv in (
        ["agents", "terminate", "7", "--kill-all-shell-sessions", "--no-message"],
        ["agents", "kill", "8", "--kill-all-shell-sessions", "--no-message"],
        ["agents", "terminate", "9", "--no-message"],
    ):
        assert wire.run(*argv) == 0
    seen = {
        r["url"].split("/")[-2]: r["json"].get("kill_all_shell_sessions", False)
        for r in wire.requests
    }
    assert seen == {"7": True, "8": True, "9": False}
    assert [r["json"]["force"] for r in wire.requests] == [False, True, False]


def test_agents_kill_forces(wire: PublicGateway, capsys: pytest.CaptureFixture[str]) -> None:
    seen = wire.respond("post", {"status": "enqueued"})
    assert wire.run("agents", "kill", str(7), "--no-message") == 0
    assert seen["url"] == f"{wire.url}/api/agents/7/terminate"
    assert seen["json"] == {"force": True}
    out = capsys.readouterr().out
    assert "kill" in out and "enqueued" in out
    assert "force_killed" not in out


def test_agents_lifecycle_verbs_forward_message(wire: PublicGateway) -> None:
    wire.respond("post", {"status": "enqueued"})
    assert wire.run("agents", "restart", "9", "--message", "Zhiyuan switching model") == 0
    assert wire.requests[-1]["json"] == {"message": "Zhiyuan switching model"}

    assert wire.run("agents", "terminate", "9", "--message", "Task #42 complete") == 0
    assert wire.requests[-1]["json"] == {"force": False, "message": "Task #42 complete"}

    assert wire.run("agents", "kill", "9", "--message", "Hung subprocess") == 0
    assert wire.requests[-1]["json"] == {"force": True, "message": "Hung subprocess"}

    wire.respond("post", {"resurrected": True})
    assert wire.run("agents", "resurrect", "9", "--message", "Resume audit") == 0
    assert wire.requests[-1]["json"] == {"prompt": "Resume audit"}


@pytest.mark.parametrize("verb", ["resurrect", "terminate", "kill"])
def test_agents_lifecycle_verbs_require_nonblank_message_choice(
    verb: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from cli.parsers import build_parser

    for bad in (
        ["agents", verb, "9"],
        ["agents", verb, "9", "--message", ""],
        ["agents", verb, "9", "--message", "   "],
        ["agents", verb, "9", "--message", "reason", "--no-message"],
    ):
        with pytest.raises(SystemExit) as raised:
            build_parser().parse_args(bad)
        assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "one of the arguments --message --no-message is required" in err
    assert "--message cannot be empty" in err
    assert "not allowed with argument" in err


def test_agents_restart_requires_nonblank_message(capsys: pytest.CaptureFixture[str]) -> None:
    from cli.parsers import build_parser

    for bad in (
        ["agents", "restart", "9"],
        ["agents", "restart", "9", "-m", ""],
        ["agents", "restart", "9", "-m", "   "],
        ["agents", "restart", "9", "--message", ""],
    ):
        with pytest.raises(SystemExit) as raised:
            build_parser().parse_args(bad)
        assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "the following arguments are required: -m/--message" in err
    assert "--message cannot be empty" in err


def test_agents_send_posts_content_and_source(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond("post", {"status": "delivered"})
    assert wire.run("agents", "send", str(5), "build done", "--source", "shell:3") == 0
    assert seen["url"] == f"{wire.url}/api/agents/5/messages"
    assert seen["json"] == {"content": "build done", "source": "shell:3"}
    assert "delivered" in capsys.readouterr().out


def test_agents_send_appends_tail_file(
    wire: PublicGateway, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "out.log"
    log.write_text("early stuff\nmiddle\n" + "x" * 5000 + "\nline a\nline b\nFAILED: test_foo\n")
    seen = wire.respond("post", {"status": "delivered"})
    assert (
        wire.run(
            "agents",
            "send",
            str(5),
            "finished",
            "--source",
            "shell:3",
            "--tail-file",
            str(log),
        )
        == 0
    )
    body = seen["json"]
    assert isinstance(body, dict)
    content = cast(dict[str, object], body)["content"]
    assert isinstance(content, str)
    assert content.startswith("finished")
    assert "Last output" in content
    assert "FAILED: test_foo" in content
    assert "early stuff" not in content
    assert "line a" in content and "x" * 100 not in content
    assert len(content) < 3000


def test_agents_send_missing_tail_file_still_delivers(
    wire: PublicGateway, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond("post", {"status": "delivered"})
    missing = tmp_path / "gone.log"
    assert (
        wire.run(
            "agents",
            "send",
            str(5),
            "finished",
            "--source",
            "shell:3",
            "--tail-file",
            str(missing),
        )
        == 0
    )
    body = seen["json"]
    assert isinstance(body, dict)
    content = cast(dict[str, object], body)["content"]
    assert isinstance(content, str)
    assert content.startswith("finished")
    assert "[tail unavailable:" in content


def test_agents_send_skips_empty_tail(
    wire: PublicGateway, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "empty.log"
    log.write_text("   \n")
    seen = wire.respond("post", {"status": "delivered"})
    assert (
        wire.run("agents", "send", str(5), "msg", "--source", "shell:3", "--tail-file", str(log))
        == 0
    )
    body = seen["json"]
    assert isinstance(body, dict)
    assert body["content"] == "msg"


def test_agents_send_surfaces_error_body(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    wire.respond("post", {"detail": "Unrecognized inbound source"}, 422)
    assert (
        wire.run(
            "agents",
            "send",
            "5",
            "msg",
            "--source",
            "external_agent:codex",
            expect="http",
            status=422,
            path="/api/agents/5/messages",
        )
        == 0
    )
    assert "Unrecognized inbound source" in capsys.readouterr().err


def test_agents_terminate_renders_the_shell_session_kill(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    wire.respond(
        "post", {"status": "already_terminated", "shell_sessions": {"when": "now", "killed": []}}
    )
    assert wire.run("agents", "terminate", str(7), "--kill-all-shell-sessions", "--no-message") == 0
    assert "no shell sessions to kill" in capsys.readouterr().out

    wire.respond("post", {"status": "enqueued"})
    assert wire.run("agents", "terminate", str(7), "--kill-all-shell-sessions", "--no-message") == 0
    assert "shell sessions NOT killed" in capsys.readouterr().out

    wire.respond("post", {"status": "enqueued", "shell_sessions": None})
    assert wire.run("agents", "terminate", str(7), "--no-message") == 0
    assert "shell" not in capsys.readouterr().out


def test_agents_compact_posts_to_the_compact_route(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond("post", {"inbound_id": 31})
    assert wire.run("agents", "compact", str(7)) == 0
    assert seen["url"] == f"{wire.url}/api/agents/7/compact"
    assert "compact requested: inbound 31" in capsys.readouterr().out


def test_agents_compact_parser_dispatches() -> None:
    import argparse

    from cli.commands.agents.parsers import add_agents_parser

    parser = argparse.ArgumentParser()
    add_agents_parser(parser.add_subparsers())
    args = parser.parse_args(["agents", "compact", "7"])
    assert args.agent_id == 7
    assert args.func.__name__ == "_h_agents_compact"


def test_agents_transfer_posts_and_renders_summary(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond(
        "post",
        {
            "agent_id": 2697,
            "from_machine": "macmini",
            "to_machine": "company-mini",
            "agent_status": "idling",
            "files_transferred": 14,
            "bytes_transferred": 4096,
            "killed_shell_sessions": [0, 2],
            "transfer_id": "01" * 16,
        },
    )
    assert (
        wire.run(
            "agents",
            "transfer",
            "2697",
            "--to",
            "company-mini",
            "--source",
            "user",
            "--message",
            "Move Output owner to company-mini",
            "--operation-key",
            "move-2697",
        )
        == 0
    )
    assert seen["url"] == f"{wire.url}/api/agents/2697/transfer"
    assert seen["json"] == {
        "to_machine": "company-mini",
        "source": "user",
        "message": "Move Output owner to company-mini",
        "operation_key": "move-2697",
    }
    captured = capsys.readouterr()
    out = captured.out
    assert "agent 2697 transfer: macmini -> company-mini (idling, 14 file(s), 4096 B)" in out
    assert "killed 2 shell session(s): 0, 2" in out


def test_agents_transfer_no_message_and_error_body(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = wire.respond(
        "post",
        {
            "agent_id": 2697,
            "from_machine": "macmini",
            "to_machine": "company-mini",
            "agent_status": "terminated",
            "files_transferred": 0,
            "bytes_transferred": 0,
            "killed_shell_sessions": [],
        },
    )
    key = "move-no-message"
    assert (
        wire.run(
            "agents",
            "transfer",
            "2697",
            "--to",
            "company-mini",
            "--no-message",
            "--operation-key",
            key,
        )
        == 0
    )
    assert seen["json"] == {"to_machine": "company-mini", "operation_key": key}
    assert "macmini -> company-mini (terminated, 0 file(s), 0 B)" in capsys.readouterr().out

    refused = wire.respond("post", {"detail": "agent 2697 is currently running on 'macmini'"}, 409)
    assert (
        wire.run(
            "agents",
            "transfer",
            "2697",
            "--to",
            "company-mini",
            "--no-message",
            "--operation-key",
            key,
            expect="http",
            status=409,
            path="/api/agents/2697/transfer",
        )
        == 0
    )
    assert refused["json"] == seen["json"]
    err = capsys.readouterr().err
    assert "currently running" in err


def test_scheduled_transfer_attempt_sends_the_existing_key(wire: PublicGateway) -> None:
    seen = wire.respond(
        "post",
        {
            "agent_id": 42,
            "from_machine": "runner-a",
            "to_machine": "runner-b",
            "agent_status": "idling",
            "files_transferred": 0,
            "bytes_transferred": 0,
            "transfer_id": "ab" * 16,
        },
    )
    assert (
        wire.run(
            "agents",
            "transfer",
            "42",
            "--scheduled-attempt",
            "--to",
            "runner-b",
            "--source",
            "agent:42",
            "--no-message",
            "--operation-key=appointment-key",
        )
        == 0
    )
    assert seen["url"] == f"{wire.url}/api/agents/42/transfer/scheduled-attempt"
    assert seen["json"] == {
        "to_machine": "runner-b",
        "source": "agent:42",
        "operation_key": "appointment-key",
    }


def test_legacy_transfer_appointment_uses_its_schedule_identity(wire: PublicGateway) -> None:
    seen = wire.respond("post", {"detail": "scheduled target was running"}, 409)
    for _ in range(2):
        assert (
            wire.run(
                "agents",
                "transfer",
                "42",
                "--to",
                "runner-b",
                "--no-message",
                "--scheduled-attempt",
                schedule_id=123,
                expect="http",
                status=409,
                path="/api/agents/42/transfer/scheduled-attempt",
            )
            == 0
        )
        assert seen["json"]["operation_key"] == "legacy-transfer-schedule:123"


def test_transfer_requires_an_operation_key_before_http(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    assert wire.run("agents", "transfer", "42", "--to", "runner-b", "--no-message") == 2
    assert "--operation-key KEY" in capsys.readouterr().err


def test_agents_transfer_parser_requires_target_and_message_choice(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cli.parsers import build_parser

    for bad in (
        ["agents", "transfer", "2697", "--no-message"],
        ["agents", "transfer", "2697", "--to", "   ", "--no-message"],
        ["agents", "transfer", "2697", "--to", "company-mini"],
        ["agents", "transfer", "2697", "--to", "company-mini", "--message", "  "],
        ["agents", "transfer", "2697", "--to", "company-mini", "--no-message", "--operation-key="],
        [
            "agents",
            "transfer",
            "2697",
            "--to",
            "company-mini",
            "--message",
            "ok",
            "--no-message",
        ],
    ):
        with pytest.raises(SystemExit) as raised:
            build_parser().parse_args(bad)
        assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "--to" in err
    assert "one of the arguments --message --no-message is required" in err


@pytest.mark.parametrize("action", ["transfer", "restart"])
def test_scheduled_lifecycle_wire(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    seen = wire.respond("post", {"schedule_id": 123, "run_at": "2026-11-18T00:00:00+00:00"})
    extra = ["--to", "runner-b", "--operation-key", "move-later"] if action == "transfer" else []
    assert (
        wire.run(
            "agents",
            action,
            "42",
            "--at",
            "+60s",
            "--source",
            "agent:42",
            "--message",
            "wrap up",
            *extra,
        )
        == 0
    )
    assert seen["params"] == {"at": "+60s"}
    assert seen["json"]["source"] == "agent:42"
    if action == "transfer":
        assert seen["json"]["operation_key"] == "move-later"
    assert "schedule_id=123" in capsys.readouterr().out


@pytest.mark.parametrize("action", ["transfer", "restart"])
def test_scheduled_lifecycle_needs_explicit_source(wire: PublicGateway, action: str) -> None:
    extra = ["--to", "runner-b", "--operation-key", "move-later"] if action == "transfer" else []
    assert wire.run("agents", action, "42", "--at", "+60s", "--message", "wrap up", *extra) == 2


@pytest.mark.parametrize(("command", "visible"), [("hide", False), ("unhide", True)])
def test_visibility_commands_send_strict_boolean(
    wire: PublicGateway, command: str, visible: bool
) -> None:
    seen = wire.respond("patch", {"display_to_user": visible, "supported": True})
    assert wire.run("agents", command, "42") == 0
    assert seen["url"] == f"{wire.url}/api/agents/42/visibility"
    assert seen["json"] == {"display_to_user": visible}


def test_release_command_sends_flags_and_provenance(wire: PublicGateway) -> None:
    seen = wire.respond("post", {"status": "idling", "visibility_supported": True})
    assert (
        wire.run(
            "agents", "release", "42", "--hide", "--message", "Clean up", "--source", "agent:9"
        )
        == 0
    )
    assert seen["url"] == f"{wire.url}/api/agents/42/release"
    assert seen["json"] == {"hide": True, "message": "Clean up", "source": "agent:9"}


def test_release_hide_warns_but_succeeds_before_visibility_migration(
    wire: PublicGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    wire.respond(
        "post",
        {
            "status": "idling",
            "visibility_supported": False,
            "killed_shell_ids": [0, 2],
            "cancelled_schedule_ids": [1],
        },
    )

    assert wire.run("agents", "release", "42", "--hide") == 0
    captured = capsys.readouterr()
    assert "closed 2 shells, cancelled 1 schedules" in captured.out
    assert "visibility migration not applied" in captured.err
