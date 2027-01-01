from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Protocol
from uuid import UUID

from base.agents.to_user.steps.render import USER_MESSAGE_STEPS_REMINDER
from base.api_contracts.host.desktop.shared_chrome import shared_chrome_rule
from base.api_contracts.host.desktop.shared_computer import shared_computer_rule
from base.host.env.agent_env import MEIVA_WORKSPACE_ENV
from base.host.env.harness_binaries import resolve_harness_binary
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import closed_cli_environment, with_launch_facts
from base.lm.harness.antigravity import (
    AgySession,
    AntigravityConfig,
    resolve_antigravity_cli_model,
)
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.claude import BridgeConfig
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.session import ResumeIdentityMismatchError
from base.lm.harness.session.mcp_server import StdioMcpServer
from base.lm.harness.wiring import cli_timezone, open_antigravity_session
from base.lm.system_note import wrap_system_note

from .desktop_mcps import desktop_mcp_environment, desktop_mcp_scopes, desktop_mcp_servers
from .sdk_tools import HostToolLaunch
from .session_config import HostHarnessConfig

type ExternalSession = ClaudeSession | CodexSession | AgySession


class OpenCodexSession(Protocol):
    def __call__(self, config: HostHarnessConfig, clock: SessionClock) -> CodexSession: ...


def _require_session_id(value: str) -> str:
    if str(UUID(value)) != value:
        raise ValueError("Host harness requires a canonical provider session UUID")
    return value


# meiva:note
# The closed EXTERNAL_CLI environment for one host-turn session: the host's shared external-CLI
# base plus the session's launch facts (the SDK tool interpreter/socket and desktop MCP sockets),
# validated by the process owner. Every adapter passes the closed environment straight to the
# child.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md
def _provider_environment(config: HostHarnessConfig) -> dict[str, str]:
    facts = {MEIVA_WORKSPACE_ENV: str(config.workspace)}
    if config.tools is not None:
        facts.update(config.tools.environment())
        facts.update(desktop_mcp_environment(config.tools.socket_path, config.environ))
    return with_launch_facts(
        ProcessKind.EXTERNAL_CLI,
        config.environ,
        facts,
        harness=config.harness.value,
    )


def _closed_environment(config: HostHarnessConfig) -> dict[str, str]:
    return closed_cli_environment(config.harness.value, recipe=_provider_environment(config))


def _desktop_servers(
    config: HostHarnessConfig, environ: Mapping[str, str]
) -> tuple[StdioMcpServer, ...]:
    if config.tools is None:
        return ()
    return desktop_mcp_servers(
        python=config.tools.python,
        agent_id=config.tools.agent_id,
        workspace=config.workspace,
        socket_path=config.tools.socket_path,
        environ=environ,
        browser=config.shared_browser,
        computer=config.computer_service,
    )


# Codex merges a server with the same name in the user's config.toml into ours, and an HTTP one
# there then stops the session from starting. Give both servers distinct Meiva names.
_CODEX_CHROME = "meiva_chrome"
_CODEX_COMPUTER = "meiva_computer"
_CODEX_SERVERS = {"chrome": _CODEX_CHROME, "computer_use": _CODEX_COMPUTER}


def provider_instructions(
    tools: HostToolLaunch | None,
    *,
    display_to_user: bool = True,
    browser: str | None = None,
    computer: str | None = None,
) -> str | None:
    parts: list[str] = []
    if tools is not None and tools.enabled:
        show_steps = tools.may_set_steps and display_to_user
        examples = (
            (tools.may_identify, "print(meiva.self.AGENT_ID)"),
            (True, "meiva.self.timeline()"),
            ("list_agents" in tools.peer_tools, "print(meiva.agents.list_agents(limit=20))"),
            ("get_status" in tools.peer_tools, "meiva.agents.get_status(agent_id)"),
            ("get_last_message" in tools.peer_tools, "meiva.agents.get_last_message(agent_id)"),
            (
                "interrupt" in tools.peer_tools,
                'meiva.agents.interrupt(agent_id, "reason", operation_key=key)',
            ),
            (
                tools.may_send,
                'meiva.agents.send_message(agent_id, "Audit ready at ./audit.md. '
                'Please review the release blocker in section 2.", operation_key=key)',
            ),
            (
                tools.may_spawn,
                'meiva.agents.spawn("task", config_overlay={"llm_model": model}, label="worker")',
            ),
            (tools.may_ask, 'meiva.ui.ask([{"title": "Which option?"}], operation_key=key)'),
            (tools.may_close_question, "meiva.ui.close_question(question_id)"),
            (
                show_steps,
                'meiva.ui.set_steps([{"title": "Phase 1", "status": "in_progress"}], '
                'goal="Ship the fix")',
            ),
        )
        methods = "\n".join(f"- `{example}`" for enabled, example in examples if enabled)
        parts.append(
            "Meiva Python SDK (Code Mode)\n"
            "The Meiva Python SDK is not exposed as MCP tools. From your shell/command tool, run "
            + """`"$MEIVA_PYTHON" -c 'import meiva; meiva.help()'`. """
            + "Use `meiva.self.WORKSPACE` in Python or `$MEIVA_WORKSPACE` and "
            "`$MEIVA_AGENT_ID` in your shell for your own workspace and ID. "
            "`meiva.agents` calls that target an Agent accept an integer alias (e.g. `228`) or a UUID. "
            "Reuse the operation key when retrying a send, interrupt, or ask.\n" + methods
        )
        if show_steps:
            parts.append(USER_MESSAGE_STEPS_REMINDER)
    if tools is not None and browser is not None:
        rule = shared_chrome_rule(browser)
        if browser == _CODEX_CHROME:
            rule += " Do not use your built-in browser."
        parts.append(f"Shared Chrome\n{rule}")
    if tools is not None and computer is not None:
        parts.append(f"Computer Use\n{shared_computer_rule(computer)}")
    return "\n\n".join(parts) or None


def agy_sdk_note(config: HostHarnessConfig) -> str | None:
    """How an Antigravity Agent reaches the SDK: the CLI has no system prompt to put it in."""
    instructions = provider_instructions(
        config.tools,
        display_to_user=config.display_to_user,
        browser="chrome" if config.shared_browser else None,
        computer="computer_use" if config.computer_service else None,
    )
    if instructions is None:
        return None
    return wrap_system_note(f"SDK guidance from MMHR:\n\n{instructions}")


def open_host_claude_session(
    config: HostHarnessConfig,
    clock: SessionClock,
    *,
    fresh: str | None,
    fork_session: bool = False,
) -> ClaudeSession:
    environ = _provider_environment(config)
    bypass = config.harness_skip_permissions
    servers = _desktop_servers(config, environ)
    names = {server.name for server in servers}
    settings = BridgeConfig(
        cwd=config.workspace,
        cli_path=resolve_harness_binary(
            str(config.executable), home=config.user_home, path_env=environ.get("PATH")
        ),
        cron_timezone=cli_timezone(environ),
        reasoning_effort=config.reasoning_effort,
        permission_mode="bypassPermissions" if bypass else "default",
        allowed_tools=(),
        new_session_id=fresh,
        fork_session=fork_session,
        mcp_servers=servers,
        denied_mcp_urls=config.bridge_mcp_urls,
        system_prompt_append=provider_instructions(
            config.tools,
            display_to_user=config.display_to_user,
            browser="chrome" if "chrome" in names else None,
            computer="computer_use" if "computer_use" in names else None,
        ),
    )
    if config.model is not None:
        settings = replace(settings, model=config.model)
    return ClaudeSession(
        settings,
        environ=environ,
        binding=SessionBinding(),
        clock=clock,
    )


def open_host_codex_session(config: HostHarnessConfig, clock: SessionClock) -> CodexSession:
    full_access = config.harness_skip_permissions
    environ = _provider_environment(config)
    servers = tuple(
        replace(server, name=_CODEX_SERVERS[server.name])
        for server in _desktop_servers(config, environ)
    )
    names = {server.name for server in servers}
    settings = CodexConfig(
        mcp_servers=servers,
        denied_mcp_urls=config.bridge_mcp_urls,
        developer_instructions=provider_instructions(
            config.tools,
            display_to_user=config.display_to_user,
            browser=_CODEX_CHROME if _CODEX_CHROME in names else None,
            computer=_CODEX_COMPUTER if _CODEX_COMPUTER in names else None,
        ),
        cwd=config.workspace,
        binary=str(config.executable),
        model=config.model,
        reasoning_effort=config.reasoning_effort,
        sandbox="danger-full-access" if full_access else "workspace-write",
        approval_policy="never",
        approval_decision="accept" if full_access else "decline",
        extra_args=("-c", 'web_search="live"') if full_access else (),
    )
    return CodexSession(
        settings,
        environ=closed_cli_environment(config.harness.value, recipe=environ),
        binding=SessionBinding(),
        clock=clock,
    )


def open_host_agy_session(
    config: HostHarnessConfig,
    clock: SessionClock,
    *,
    on_process: Callable[[int], Awaitable[None]],
) -> AgySession:
    environ = _provider_environment(config)
    settings = AntigravityConfig(
        cwd=config.workspace,
        executable=(str(config.executable),),
        skip_permissions=config.harness_skip_permissions,
    )
    if config.model is not None:
        settings = replace(
            settings, model=resolve_antigravity_cli_model(config.model, config.reasoning_effort)
        )
    desktop_scopes = desktop_mcp_scopes(_desktop_servers(config, environ), environ=environ)
    return open_antigravity_session(
        settings,
        environ=_closed_environment(config),
        binding=SessionBinding(),
        clock=clock,
        mcp_scopes=desktop_scopes,
        denied_mcp_urls=config.bridge_mcp_urls,
        on_process=on_process,
    )


def opened_identity(
    session: ExternalSession, expected: str | None, *, fork_from: str | None = None
) -> str:
    opened = session.session_id
    if opened is not None:
        if expected is not None and opened != expected:
            raise ResumeIdentityMismatchError("Provider opened a different session")
        if fork_from is not None and opened == fork_from:
            raise ResumeIdentityMismatchError("Provider forked into its source session")
        return _require_session_id(opened)
    if isinstance(session, ClaudeSession) and expected is not None:
        return expected
    raise RuntimeError("Provider did not open a session")
