from __future__ import annotations

from pathlib import Path

import pytest

from base.lm.harness.codex import CodexConfig, CodexWorkspacePolicy
from base.lm.harness.codex.requests import (
    CLIENT_NAME,
    CLIENT_VERSION,
    INITIALIZED,
    OpenedThread,
    RequestAnswer,
    answer_request,
    initialize_request,
    interrupt_request,
    open_thread_request,
    steer_request,
    turn_start_request,
)
from base.lm.harness.delivery import HarnessInput, ImageBlock, TextBlock


def test_the_handshake_names_this_client() -> None:
    assert initialize_request() == (
        "initialize",
        {"clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION}, "capabilities": {}},
    )
    assert (CLIENT_NAME, CLIENT_VERSION, INITIALIZED) == ("meiva-codex-bridge", "1", "initialized")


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
            "excludeTurns": True,
            "cwd": "/elsewhere",
            "approvalPolicy": "untrusted",
            "sandbox": "read-only",
            "config": {"shell_environment_policy": {"inherit": "all"}},
            "model": "gpt-5-codex",
        },
    )


def test_managed_workspace_uses_the_named_profile_for_fresh_and_cold_threads() -> None:
    for previous, expected in ((None, "thread/start"), ("old-thread", "thread/resume")):
        method, parameters = open_thread_request(
            previous,
            CodexConfig(
                cwd=Path("/workspace"),
                model="gpt-5.4",
                sandbox="workspace-write",
                approval_decision="decline",
                workspace_policy=CodexWorkspacePolicy(Path("/workspace")),
                developer_instructions="Public reply marker fixture",
            ),
        )
        assert method == expected
        assert parameters["permissions"] == "meiva-managed-workspace"
        assert parameters["runtimeWorkspaceRoots"] == ["/workspace"]
        assert parameters["developerInstructions"] == "Public reply marker fixture"
        assert parameters.get("threadId") == previous
        assert "sandbox" not in parameters and "config" not in parameters


@pytest.mark.parametrize("resume", [None, "0190a000-0000-7ae5-874e-57999af9eaa6"])
def test_managed_full_access_pins_a_separate_profile(resume: str | None) -> None:
    workspace = Path("/workspace")
    policy = CodexWorkspacePolicy(workspace, full_access=True)
    config = CodexConfig(cwd=workspace, workspace_policy=policy)
    options = config.command()
    assert 'default_permissions="meiva-managed-full-access"' in options
    assert 'web_search="live"' in options
    assert 'shell_environment_policy.inherit="none"' in options
    assert (
        'permissions.meiva-managed-full-access={filesystem={":root"="write"},network={enabled=true}}'
        in options
    )
    method, params = open_thread_request(resume, config)
    assert method == ("thread/start" if resume is None else "thread/resume")
    assert params["permissions"] == policy.profile
    assert params["approvalPolicy"] == "never"
    assert "sandbox" not in params
    assert params.get("threadId") == resume


def test_managed_full_access_requires_the_matching_launch_policy() -> None:
    workspace = Path("/workspace")
    policy = CodexWorkspacePolicy(workspace, full_access=True)
    with pytest.raises(ValueError, match="explicit managed launch policy"):
        _ = CodexConfig(
            cwd=workspace,
            sandbox="workspace-write",
            approval_decision="decline",
            workspace_policy=policy,
        )


def test_managed_full_access_rejects_restricted_or_unmanaged_effective_settings() -> None:
    policy = CodexWorkspacePolicy(Path("/workspace"), full_access=True)
    config = {
        "default_permissions": policy.profile,
        "approval_policy": "never",
        "web_search": "live",
        "permissions": {
            policy.profile: {"filesystem": {":root": "write"}, "network": {"enabled": True}},
        },
        "shell_environment_policy": {"inherit": "none"},
        "features": {"plugins": False},
        "mcp_servers": {"unmanaged": {"enabled": False}},
        "projects": {"/workspace": {"trust_level": "untrusted"}},
    }
    for shell_set in (
        {},
        {
            "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING": "1",
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
            "MAX_THINKING_TOKENS": "1024",
        },
    ):
        shell = {"inherit": "none", "set": shell_set}
        policy.verify_configuration({"config": config | {"shell_environment_policy": shell}})
    for changed in (
        {"features": {"plugins": True}},
        {"web_search": "disabled"},
        {
            "permissions": {
                policy.profile: {"filesystem": {":root": "write"}, "network": {"enabled": False}},
            }
        },
        {"mcp_servers": {"unmanaged": {"enabled": True}}},
    ):
        with pytest.raises(ValueError):
            policy.verify_configuration({"config": config | changed})
    opened = {
        "activePermissionProfile": {"id": policy.profile, "extends": None},
        "thread": {"id": "0190a000-0000-7ae5-874e-57999af9eaa6", "cwd": "/workspace"},
        "cwd": "/workspace",
        "runtimeWorkspaceRoots": ["/workspace"],
        "sandbox": {"type": "dangerFullAccess"},
        "approvalPolicy": "never",
    }
    policy.verify_thread(opened, resume=None, model=None)
    with pytest.raises(ValueError):
        policy.verify_thread(
            opened | {"sandbox": {"type": "workspaceWrite"}}, resume=None, model=None
        )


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


def test_an_unset_model_is_left_to_the_accounts_own_default() -> None:
    _, params = open_thread_request(
        None,
        CodexConfig(cwd=Path("/workspace")),
    )
    assert "model" not in params and "developerInstructions" not in params


def test_a_turn_text_is_sent_as_one_text_input_with_the_input_key() -> None:
    assert turn_start_request("thread-1", HarnessInput.of("k-1", "do the thing")) == (
        "turn/start",
        {
            "threadId": "thread-1",
            "clientUserMessageId": "k-1",
            "input": [{"type": "text", "text": "do the thing"}],
        },
    )


def test_an_image_is_sent_as_a_data_url_after_the_text() -> None:
    image = ImageBlock("image/png", "aGk=")
    assert steer_request("thread-1", "turn-9", HarnessInput.of("k-2", "look", (image,))) == (
        "turn/steer",
        {
            "threadId": "thread-1",
            "expectedTurnId": "turn-9",
            "clientUserMessageId": "k-2",
            "input": [
                {"type": "text", "text": "look"},
                {"type": "image", "url": "data:image/png;base64,aGk="},
            ],
        },
    )


def test_an_interrupt_names_the_thread_and_the_providers_turn() -> None:
    assert interrupt_request("thread-1", "codex-turn-9") == (
        "turn/interrupt",
        {"threadId": "thread-1", "turnId": "codex-turn-9"},
    )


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


def test_a_fresh_thread_that_names_no_id_stays_empty() -> None:
    assert OpenedThread.of({}, resume=None, model="configured", cwd="/workspace").session_id == ""


def test_the_blocks_of_one_input_keep_their_order_in_the_input_array() -> None:
    image = ImageBlock("image/png", "aGk=")
    item = HarnessInput("k-3", (TextBlock("one"), image, TextBlock("two"), TextBlock("three")))

    _, params = turn_start_request("thread-1", item)

    assert params["input"] == [
        {"type": "text", "text": "one"},
        {"type": "image", "url": "data:image/png;base64,aGk="},
        {"type": "text", "text": "two"},
        {"type": "text", "text": "three"},
    ]
