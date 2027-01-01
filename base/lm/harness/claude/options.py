from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from base.lm.harness.claude.config import BridgeConfig


# meiva:note
# The exact argv handed to the `claude` CLI over bidirectional stream-json stdio.
# `--system-prompt` is intentionally never passed: leaving it unset preserves the
# CLI's native `claude_code` prompt, and `system_prompt_append` rides only via
# `--append-system-prompt`. `--resume=` and `--session-id=` always use the equals
# form so a dash-leading value cannot be parsed as another flag.
# `--replay-user-messages` is always on because delivery acknowledgements depend
# on echoed input uuids.
# meiva:link base/lm/harness/claude/docs/claude.md
def _append_session_args(args: list[str], config: BridgeConfig, resume: str | None) -> None:
    if config.fork_session and resume is None:
        raise ValueError("fork_session requires resume")
    if config.new_session_id is not None and resume is not None and not config.fork_session:
        raise ValueError("cannot set both new_session_id and resume")
    if resume is not None:
        args.append(f"--resume={resume}")
        if config.fork_session:
            args.append("--fork-session")
    if config.new_session_id is not None:
        args.append(f"--session-id={config.new_session_id}")


def _append_mcp_and_tools(args: list[str], config: BridgeConfig) -> None:
    if config.tools is not None:
        args.extend(["--tools", ",".join(config.tools)])
    if config.mcp_servers:
        servers = {
            server.name: {
                "type": "stdio",
                "command": str(server.command),
                "args": list(server.args),
                "env": dict(server.env),
            }
            for server in config.mcp_servers
        }
        args.extend(["--mcp-config", json.dumps({"mcpServers": servers})])
    if config.allowed_tools:
        args.extend(["--allowedTools", ",".join(config.allowed_tools)])


def build_cli_args(
    config: BridgeConfig,
    *,
    cli_path: str,
    resume: str | None = None,
) -> tuple[str, ...]:
    args: list[str] = [
        cli_path,
        "--output-format",
        "stream-json",
        "--verbose",
        # Claude in Chrome drives the user's own daily Chrome.
        "--no-chrome",
    ]
    if config.system_prompt_append is not None:
        args.extend(["--append-system-prompt", config.system_prompt_append])
    if config.exclude_dynamic_system_prompt_sections:
        args.append("--exclude-dynamic-system-prompt-sections")
    _append_mcp_and_tools(args, config)
    if config.denied_mcp_urls:
        denied = [
            {"serverUrl": url + suffix} for url in config.denied_mcp_urls for suffix in ("", "/")
        ]
        args.extend(["--settings", json.dumps({"deniedMcpServers": denied})])
    args.extend(["--model", config.model])
    if config.fallback_model is not None:
        args.extend(["--fallback-model", config.fallback_model])
    args.extend(["--permission-mode", config.permission_mode])
    _append_session_args(args, config, resume)
    args.append("--include-partial-messages")
    args.append("--replay-user-messages")
    args.extend(["--thinking", "adaptive", "--thinking-display", "summarized"])
    if config.reasoning_effort is not None:
        args.extend(["--effort", config.reasoning_effort])
    if config.autocompact_tokens is not None:
        args.extend(["--autocompact", str(config.autocompact_tokens)])
    args.extend(["--input-format", "stream-json"])
    return tuple(args)


# meiva:note
# Child environment passed straight to `create_subprocess_exec(..., env=env)`
# after `closed_cli_environment("claude_code", ...)`. Keeps
# `CLAUDE_CODE_ENTRYPOINT=sdk-py` for protocol parity with the CLI control
# handshake while dropping SDK-only version metadata.
# meiva:link base/lm/harness/claude/docs/claude.md
def build_child_env(environ: Mapping[str, str], *, cwd: Path | None = None) -> dict[str, str]:
    env = dict(environ)
    env["CLAUDE_CODE_ENTRYPOINT"] = "sdk-py"
    env["CLAUDE_CODE_ENABLE_TELEMETRY"] = "0"
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    # In a long turn the CLI tells the model that the user has not heard from it. That contradicts
    # MMHR's rules on what reaches the user. The variable is not in the CLI's documentation.
    env["CLAUDE_CODE_SILENT_TURN_REMINDER"] = "0"
    if cwd is not None:
        env["PWD"] = str(cwd)
    return env
