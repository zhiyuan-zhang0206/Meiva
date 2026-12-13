import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    OwnerHarnessConfig,
    OwnerToolLaunch,
    open_owner_codex_session,
)


@pytest.fixture
def executable(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "codex"
    _ = path.write_text("#!/bin/sh\nexit 1\n")
    path.chmod(0o700)
    return path


@pytest.mark.parametrize("full_access", [False, True])
def test_ordinary_codex_keeps_the_legacy_thread_profile(
    executable: Path, full_access: bool
) -> None:
    root = executable.parent
    config = open_owner_codex_session(
        OwnerHarnessConfig(
            Harness.CODEX,
            root,
            {"HOME": str(root)},
            executable,
            root,
            harness_skip_permissions=full_access,
        ),
        system_clock(),
        live_reply=False,
    ).config

    assert config.workspace_policy is None
    assert (config.sandbox, config.approval_policy, config.approval_decision) == (
        "danger-full-access",
        "never",
        "accept",
    )
    search_override = ("-c", 'web_search="live"') if full_access else ()
    assert config.command() == (
        str(executable),
        "app-server",
        "--listen",
        "stdio://",
        *search_override,
    )


@pytest.mark.parametrize("full_access", [False, True])
def test_managed_codex_keeps_the_turn_bound_sdk(executable: Path, full_access: bool) -> None:
    root = executable.parent
    _ = (root / "config.toml").write_text('[mcp_servers.external]\ncommand="external"\n')
    tools = OwnerToolLaunch(
        root / "sdk.sock", Path(sys.executable), lambda _: nullcontext(), may_send=False
    )
    config = open_owner_codex_session(
        OwnerHarnessConfig(
            Harness.CODEX,
            root,
            {"HOME": str(root)},
            executable,
            root,
            tools=tools,
            codex_workspace_tools=True,
            harness_skip_permissions=full_access,
        ),
        system_clock(),
        live_reply=False,
    ).config

    policy = config.workspace_policy
    assert policy is not None and policy.full_access is full_access
    assert policy.disabled_mcp == ("external",)
    assert policy.sdk is not None and policy.sdk.tools == ("agent_identity",)
    assert policy.sdk.socket == tools.socket_path
    assert config.approval_policy == "never"
    assert (config.sandbox, config.approval_decision) == (
        ("danger-full-access", "accept") if full_access else ("workspace-write", "decline")
    )
