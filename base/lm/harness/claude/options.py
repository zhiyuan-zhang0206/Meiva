from __future__ import annotations

from collections.abc import Collection, Mapping

from base.lm.harness.claude.auth import build_env
from base.lm.harness.claude.config import BridgeConfig
from base.native_process.umask.masks import launcher_for


def telemetry_env(endpoint: str, agent_id: int, *, trace_enabled: bool) -> dict[str, str]:
    endpoint = endpoint.rstrip("/")
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1" if trace_enabled else "0",
        "ENABLE_BETA_TRACING_DETAILED": "0",
        "BETA_TRACING_ENDPOINT": "",
        "OTEL_SERVICE_NAME": "claude-code",
        "OTEL_RESOURCE_ATTRIBUTES": (
            f"meiva.agent_id={agent_id},harness=claude_code,service.instance.id=meiva-agent-{agent_id}"
        ),
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": f"{endpoint}/v1/logs",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"{endpoint}/v1/traces",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": f"{endpoint}/v1/metrics",
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE": "cumulative",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "otlp",
        "OTEL_TRACES_EXPORTER": "otlp" if trace_enabled else "none",
        "OTEL_LOG_USER_PROMPTS": "0",
        "OTEL_LOG_ASSISTANT_RESPONSES": "0",
        "OTEL_LOG_TOOL_DETAILS": "0",
        "OTEL_LOG_TOOL_CONTENT": "0",
        "OTEL_LOG_MANAGED_SETTINGS": "0",
        "OTEL_LOG_RAW_API_BODIES": "0",
        "OTEL_METRICS_INCLUDE_SESSION_ID": "false",
        "OTEL_METRICS_INCLUDE_ACCOUNT_UUID": "false",
        "OTEL_METRICS_INCLUDE_RESOURCE_ATTRIBUTES": "false",
        "OTEL_METRICS_INCLUDE_REPOSITORY": "false",
    }


def _tool_options(config: BridgeConfig, option_fields: Collection[str]) -> dict[str, object]:
    values: dict[str, object] = {}
    allowed = list(config.allowed_tools)
    if (local := config.local_mcp) is not None:
        if not {"mcp_servers", "allowed_tools"}.issubset(option_fields):
            raise ValueError("The installed Claude SDK cannot connect approved local tools")
        values["mcp_servers"] = {
            local.name: {
                "type": "stdio",
                "command": str(local.command),
                "args": list(local.arguments),
                "env": dict(local.environment),
            },
        }
        allowed.extend(f"mcp__{local.name}__{tool}" for tool in local.allowed)
    if allowed or local is not None:
        if "allowed_tools" not in option_fields:
            raise ValueError("the installed Claude SDK does not support explicit tool approvals")
        values["allowed_tools"] = allowed
    return values


# meiva:note
# The keyword values one session hands the SDK's option class, and the two that ride only when
# they are real. `cli_path` rides only when the CLI was resolved: a machine without the extra
# has no path to pin, and an injected SDK is a test double that must not be asked to run the
# binary. The SDK starts the CLI itself and takes no umask, so the CLI starts through the launcher
# that resets it to the agent-child mask: the CLI and every command it runs create files as the
# user's shell would, though the host's own unit is owner-only. `thinking` rides only when the option class has the field at all — Python's own
# Claude Code SDK takes it, while a test double that models the older option set would reject
# it. Everything else is the boundary this adapter promises the CLI: the model's full id, the
# workspace as the CLI's cwd, the capability list, optional host-approved MCP tools,
# partial messages on, `replay-user-messages` so every input is echoed with its uuid (the
# acknowledgement the adapter rests on; an SDK that cannot pass it is refused), and the allowlisted
# child environment.
#
# `system_prompt` is the CLI's own `claude_code` preset, named explicitly. Left unset, the SDK
# sends `--system-prompt ""` and the model gets a ~485-character stub instead of the harness's
# default prompt; the preset without `append` sends no flag, so the CLI's prompt stands untouched.
# An SDK that cannot take the option fails the session rather than quietly running on the stub.
# meiva:link base/lm/harness/claude/docs/claude.md
def option_values(
    config: BridgeConfig,
    *,
    environ: Mapping[str, str],
    cli_path: str | None,
    option_fields: Collection[str],
    resume: str | None,
) -> dict[str, object]:
    values: dict[str, object] = {}
    if config.new_session_id is not None:
        if resume is not None or "session_id" not in option_fields:
            raise ValueError("the installed Claude SDK cannot reserve this fresh session")
        values["session_id"] = config.new_session_id
    if "thinking" in option_fields:
        values["thinking"] = {"type": "adaptive", "display": "summarized"}
    if "extra_args" not in option_fields:
        raise ValueError("the installed Claude SDK cannot pass replay-user-messages to the CLI")
    values["extra_args"] = {"replay-user-messages": None}
    if config.reasoning_effort is not None:
        if "effort" not in option_fields:
            raise ValueError("the installed Claude SDK does not support the selected effort")
        values["effort"] = config.reasoning_effort
    if "system_prompt" not in option_fields:
        raise ValueError("the installed Claude SDK does not support the system prompt preset")
    values.update(_tool_options(config, option_fields))
    env = build_env(environ, config.auth, host=environ)
    env.update(TRACEPARENT="", TRACESTATE="", CLAUDE_CODE_ENABLE_TELEMETRY="0")
    if config.otlp_endpoint is not None and config.agent_id is not None:
        env.update(
            telemetry_env(config.otlp_endpoint, config.agent_id, trace_enabled=config.trace_enabled)
        )
    if cli_path is not None:
        values["cli_path"], env = launcher_for(cli_path, env)
    system_prompt = {"type": "preset", "preset": "claude_code"}
    if config.system_prompt_append is not None:
        system_prompt["append"] = config.system_prompt_append
    values.update(
        system_prompt=system_prompt,
        model=config.model,
        cwd=str(config.cwd),
        tools=None if config.tools is None else list(config.tools),
        permission_mode=config.permission_mode,
        include_partial_messages=True,
        max_buffer_size=config.max_buffer_size,
        env=env,
        resume=resume,
    )
    return values
