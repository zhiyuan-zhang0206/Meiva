from __future__ import annotations

from dataclasses import dataclass

from base.lm.harness.codex.app_server.config import CodexConfig
from base.lm.harness.codex.frames import JsonObject, RequestParams, as_object, as_text
from base.lm.harness.codex.mapping import approval_denial
from base.lm.harness.delivery import HarnessInput, ImageBlock, TextBlock
from base.lm.harness.session.mcp_server import matches_mcp_url

# meiva:note
# What this bridge tells the app-server about itself. The version is the protocol handshake's, not a
# package version: the app-server only needs to see that the client names itself.
CLIENT_NAME = "meiva-codex-bridge"
CLIENT_VERSION = "1"

# meiva:note
# The notification that ends the handshake. `initialize` answers; until `initialized` arrives the
# server treats every other call as premature.
INITIALIZED = "initialized"

# meiva:note
# The methods that ask a human to allow one action: the two current approval requests and the
# legacy patch one. A decline of any of them is recorded on the turn as a permission denial.
_APPROVAL_METHODS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "applyPatchApproval",
    }
)


def initialize_request() -> tuple[str, JsonObject]:
    return (
        "initialize",
        {
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
            "capabilities": {},
        },
    )


# meiva:note
# The method and payload that open the thread: both `thread/start` and `thread/resume` carry the
# working directory, sandbox, approval policy and full shell environment inheritance, because
# `thread/resume` otherwise resets the thread's execution policy to `read-only` with restricted
# network and strips inherited environment variables. `model` is omitted rather than sent empty: an unset model means the account's default, not a request for
# no model.
def open_thread_request(
    resume: str | None,
    config: CodexConfig,
    *,
    fork_from: str | None = None,
    inherited_config: JsonObject | None = None,
) -> tuple[str, JsonObject]:
    if resume is not None and fork_from is not None:
        raise ValueError("cannot set both resume and fork_from")
    overrides: JsonObject = {"shell_environment_policy": {"inherit": "all"}}
    inherited = as_object(as_object(inherited_config).get("mcp_servers"))
    mounted = {server.name for server in config.mcp_servers}
    for name, server in inherited.items():
        if name not in mounted and matches_mcp_url(
            as_object(server).get("url"), config.denied_mcp_urls
        ):
            overrides[f"mcp_servers.{name}.enabled"] = False
    for server in config.mcp_servers:
        overrides[f"mcp_servers.{server.name}"] = {
            "command": str(server.command),
            "args": list(server.args),
            "env": dict(server.env),
        }
    params: JsonObject = {
        "cwd": str(config.cwd),
        "approvalPolicy": config.approval_policy,
        "sandbox": config.sandbox,
        "config": overrides,
    }
    if config.model:
        params["model"] = config.model
    if config.service_tier and config.service_tier.strip():
        params["serviceTier"] = config.service_tier.strip()
    if config.developer_instructions is not None:
        params["developerInstructions"] = config.developer_instructions
    if fork_from:
        return ("thread/fork", {"threadId": fork_from, **params})
    if resume:
        return ("thread/resume", {"threadId": resume, **params})
    return ("thread/start", params)


# meiva:note
# The `input` array of one delivered input: its blocks in order, each text as a text item and each
# image as a data URL. `image` with a `url` is the app-server schema's own shape for an inline image;
# Codex app-server 0.166.0 was recorded accepting inline data URLs between text items, and echoing the
# `userMessage` with our `clientId` and the items unchanged.
# meiva:link base/lm/harness/codex/docs/codex.md
def _input_blocks(item: HarnessInput) -> list[JsonObject]:
    out: list[JsonObject] = []
    for block in item.blocks:
        if isinstance(block, TextBlock):
            out.append({"type": "text", "text": block.text})
        elif isinstance(block, ImageBlock):
            out.append(
                {"type": "image", "url": f"data:{block.mime_type};base64,{block.data_base64}"}
            )
        else:
            raise TypeError(f"Codex does not support {block.type!r} input blocks")
    return out


def turn_start_request(
    thread_id: str | None,
    item: HarnessInput,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
) -> tuple[str, JsonObject]:
    params: JsonObject = {
        "threadId": thread_id,
        "clientUserMessageId": item.key,
        "input": _input_blocks(item),
    }
    if model is not None:
        params["model"] = model
    if reasoning_effort is not None:
        params["effort"] = reasoning_effort
    if service_tier is not None and service_tier.strip():
        params["serviceTier"] = service_tier.strip()
    return "turn/start", params


def interrupt_request(thread_id: str, turn_id: str) -> tuple[str, JsonObject]:
    return ("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})


def steer_request(thread_id: str, turn_id: str, item: HarnessInput) -> tuple[str, JsonObject]:
    return (
        "turn/steer",
        {
            "threadId": thread_id,
            "expectedTurnId": turn_id,
            "clientUserMessageId": item.key,
            "input": _input_blocks(item),
        },
    )


# meiva:note
# The frame one server request is answered with, and the denial to record when it is one this
# bridge refuses: a request the bridge declines is an action the turn did not take, and the agent
# reads the refusal from the denial the turn carries.
@dataclass(frozen=True, slots=True)
class RequestAnswer:
    answer: JsonObject
    denial: str | None = None


# meiva:note
# The bridge owns no approval surface of its own: it answers with the decision the caller
# configured, and for the two current approval methods that decision is the answer verbatim.
# `applyPatchApproval` keeps the legacy vocabulary (`approved`/`denied`) because the method
# predates `accept`/`decline`. Permissions are granted empty and user input is answered empty:
# inventing either would let an agent believe it had widened its sandbox or heard from a person.
def answer_request(method: str, params: RequestParams, *, decision: str) -> RequestAnswer:
    if method in _APPROVAL_METHODS:
        denial = approval_denial(method, params) if decision == "decline" else None
        if method == "applyPatchApproval":
            return RequestAnswer(
                {"decision": "approved" if decision == "accept" else "denied"}, denial
            )
        return RequestAnswer({"decision": decision}, denial)
    if method == "item/permissions/requestApproval":
        return RequestAnswer({"permissions": {}, "scope": "turn"})
    if method == "item/tool/requestUserInput":
        return RequestAnswer({"answers": {}})
    if method == "mcpServer/elicitation/request":
        return RequestAnswer({"action": "decline"}, approval_denial(method, params))
    return RequestAnswer({})


# meiva:note
# The thread an answered `thread/start` or `thread/resume` opened: its id, and the model and
# working directory the app-server reports for it. A reply that names no id keeps the id that was
# resumed, and a fresh thread that names none stays empty rather than borrowing the request's.
@dataclass(frozen=True, slots=True)
class OpenedThread:
    session_id: str
    model: str | None
    cwd: str
    rollout_path: str | None = None

    @classmethod
    def of(
        cls, result: RequestParams, *, resume: str | None, model: str | None, cwd: str
    ) -> OpenedThread:
        thread = as_object(result.get("thread"))
        return cls(
            session_id=str(thread.get("id") or (resume or "")),
            model=as_text(result.get("model")) or as_text(thread.get("model")) or model,
            cwd=as_text(result.get("cwd")) or as_text(thread.get("cwd")) or cwd,
            rollout_path=as_text(thread.get("path")),
        )
