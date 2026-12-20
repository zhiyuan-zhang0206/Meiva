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
def build_cli_args(
    config: BridgeConfig,
    *,
    cli_path: str,
    resume: str | None = None,
) -> tuple[str, ...]:
    if config.new_session_id is not None and resume is not None:
        raise ValueError("cannot set both new_session_id and resume")
    args: list[str] = [
        cli_path,
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    if config.system_prompt_append is not None:
        args.extend(["--append-system-prompt", config.system_prompt_append])
    if config.tools is not None:
        args.extend(["--tools", ",".join(config.tools)])
    allowed = list(config.allowed_tools)
    if (local := config.local_mcp) is not None:
        mcp_config = {
            "mcpServers": {
                local.name: {
                    "type": "stdio",
                    "command": str(local.command),
                    "args": list(local.arguments),
                    "env": dict(local.environment),
                }
            }
        }
        args.extend(["--mcp-config", json.dumps(mcp_config)])
        allowed.extend(f"mcp__{local.name}__{tool}" for tool in local.allowed)
    if allowed:
        args.extend(["--allowedTools", ",".join(allowed)])
    args.extend(["--model", config.model])
    args.extend(["--permission-mode", config.permission_mode])
    if resume is not None:
        args.append(f"--resume={resume}")
    if config.new_session_id is not None:
        args.append(f"--session-id={config.new_session_id}")
    args.append("--include-partial-messages")
    args.append("--replay-user-messages")
    args.extend(["--thinking", "adaptive", "--thinking-display", "summarized"])
    if config.reasoning_effort is not None:
        args.extend(["--effort", config.reasoning_effort])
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
    if cwd is not None:
        env["PWD"] = str(cwd)
    return env
