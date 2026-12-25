from __future__ import annotations

from pathlib import Path

import pytest

from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.app_server.requests import (
    OpenedThread,
    RequestAnswer,
    answer_request,
    open_thread_request,
    turn_start_request,
)
from base.lm.harness.delivery import AudioBlock, FileBlock, HarnessInput, VideoBlock
from base.lm.harness.session.mcp_server import StdioMcpServer


def test_a_recorded_thread_resumes_with_the_selected_model() -> None:
    assert open_thread_request(
        "thread-old",
        CodexConfig(
            cwd=Path("/elsewhere"),
            model="gpt-5-codex",
            approval_policy="untrusted",
            sandbox="read-only",
        ),
    ) == (
        "thread/resume",
        {
            "threadId": "thread-old",
            "cwd": "/elsewhere",
            "approvalPolicy": "untrusted",
            "sandbox": "read-only",
            "config": {"shell_environment_policy": {"inherit": "all"}},
            "model": "gpt-5-codex",
        },
    )


@pytest.mark.parametrize(
    ("sandbox", "approval_policy"),
    [("workspace-write", "never"), ("danger-full-access", "on-request")],
)
def test_bypass_requires_both_full_access_and_no_approvals(
    sandbox: str, approval_policy: str
) -> None:
    config = CodexConfig(cwd=Path("/workspace"), sandbox=sandbox, approval_policy=approval_policy)
    assert config.command() == ("codex", "app-server", "--listen", "stdio://")


def test_a_fresh_thread_carries_the_callers_policy_and_inherits_the_environment() -> None:
    method, params = open_thread_request(
        None,
        CodexConfig(
            cwd=Path("/workspace"),
            model="gpt-5-codex",
            approval_policy="untrusted",
            sandbox="workspace-write",
        ),
    )
    assert method == "thread/start"
    assert params == {
        "cwd": "/workspace",
        "approvalPolicy": "untrusted",
        "sandbox": "workspace-write",
        "config": {"shell_environment_policy": {"inherit": "all"}},
        "model": "gpt-5-codex",
    }


def test_an_accepted_command_is_answered_with_the_configured_decision() -> None:
    answer = answer_request(
        "item/commandExecution/requestApproval", {"command": "rm -rf build"}, decision="accept"
    )
    assert answer == RequestAnswer({"decision": "accept"})


def test_a_declined_command_is_answered_and_recorded_as_a_denial() -> None:
    answer = answer_request(
        "item/commandExecution/requestApproval", {"command": "rm -rf build"}, decision="decline"
    )
    assert answer.answer == {"decision": "decline"}
    assert answer.denial == "command: rm -rf build"


def test_the_legacy_patch_approval_keeps_its_own_vocabulary() -> None:
    accepted = answer_request("applyPatchApproval", {"callId": "call-1"}, decision="accept")
    assert (accepted.answer, accepted.denial) == ({"decision": "approved"}, None)
    declined = answer_request("applyPatchApproval", {"callId": "call-1"}, decision="decline")
    assert (declined.answer, declined.denial) == ({"decision": "denied"}, "applyPatchApproval")


def test_permissions_and_user_input_are_answered_empty() -> None:
    assert answer_request("item/permissions/requestApproval", {}, decision="accept").answer == {
        "permissions": {},
        "scope": "turn",
    }
    assert answer_request("item/tool/requestUserInput", {}, decision="accept").answer == {
        "answers": {}
    }
    unknown = answer_request("item/somethingElse", {}, decision="accept")
    assert (unknown.answer, unknown.denial) == ({}, None)


def test_an_opened_thread_reads_its_id_model_and_directory() -> None:
    opened = OpenedThread.of(
        {"thread": {"id": "thread-1", "cwd": "/app"}, "model": "gpt-5-codex"},
        resume=None,
        model="configured",
        cwd="/workspace",
    )
    assert opened == OpenedThread(session_id="thread-1", model="gpt-5-codex", cwd="/app")


def test_a_resume_that_names_no_id_keeps_the_one_it_resumed() -> None:
    opened = OpenedThread.of(
        {"thread": {}}, resume="thread-old", model="configured", cwd="/workspace"
    )
    assert (opened.session_id, opened.model, opened.cwd) == (
        "thread-old",
        "configured",
        "/workspace",
    )


def test_a_thread_mounts_the_callers_mcp_servers_beside_its_own_config() -> None:
    server = StdioMcpServer("chrome", Path("/usr/bin/python3"), ("-m", "x"), (("SOCKET", "/s"),))
    for resume in (None, "thread-old"):
        _, params = open_thread_request(
            resume, CodexConfig(cwd=Path("/workspace"), mcp_servers=(server,))
        )
        # A dotted key adds one server; a `mcp_servers` table would replace the user's own.
        assert params["config"] == {
            "shell_environment_policy": {"inherit": "all"},
            "mcp_servers.chrome": {
                "command": "/usr/bin/python3",
                "args": ["-m", "x"],
                "env": {"SOCKET": "/s"},
            },
        }


def test_mcp_elicitation_request_is_explicitly_declined() -> None:
    declined = answer_request(
        "mcpServer/elicitation/request",
        {"serverName": "chrome", "mode": "form", "message": "login"},
        decision="accept",
    )
    assert declined == RequestAnswer({"action": "decline"}, "mcp elicitation: chrome")
    unnamed = answer_request("mcpServer/elicitation/request", {}, decision="decline")
    assert unnamed == RequestAnswer({"action": "decline"}, "mcp elicitation")


def test_service_tier_is_passed_only_when_non_empty() -> None:
    for resume in (None, "thread-old"):
        _, params = open_thread_request(
            resume, CodexConfig(cwd=Path("/workspace"), service_tier=" fast ")
        )
        assert params["serviceTier"] == "fast"
        _, blank_params = open_thread_request(
            resume, CodexConfig(cwd=Path("/workspace"), service_tier="   ")
        )
        assert "serviceTier" not in blank_params

    _, turn_params = turn_start_request(
        "thread-1", HarnessInput.of("k-1", "run"), service_tier="ultrafast"
    )
    assert turn_params["serviceTier"] == "ultrafast"
    _, unset_turn_params = turn_start_request(
        "thread-1", HarnessInput.of("k-2", "run"), service_tier="  "
    )
    assert "serviceTier" not in unset_turn_params


@pytest.mark.parametrize(
    "block",
    [
        AudioBlock("audio/wav", "YQ=="),
        VideoBlock("video/mp4", "YQ=="),
        FileBlock("application/pdf", "YQ=="),
    ],
)
def test_codex_rejects_non_image_media_blocks(block: AudioBlock | VideoBlock | FileBlock) -> None:
    with pytest.raises(TypeError, match="Codex does not support"):
        _ = turn_start_request("thread-1", HarnessInput("k-media", (block,)))
