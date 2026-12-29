import os
import socket
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

from base.api_contracts.host.capabilities.host_capability_wire import SDK_SLOW_TIMEOUT_SECONDS
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import SpawnAgent
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.daemon.host_sdk import HostSDKClient, HostSDKError
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV


def _set_steps(client: HostSDKClient) -> str:
    os.environ[HOST_SDK_SOCKET_ENV] = str(client.path)
    from pydantic import TypeAdapter

    from meiva import ui

    snapshot = ui.set_steps([{"title": "Phase 1", "status": "in_progress"}], goal="Ship phase 1")
    items = TypeAdapter(list[dict[str, object]]).validate_python(snapshot["steps"])
    return str(len(items))


_AGENT_CALLS = frozenset(
    {
        "list",
        "list-unwrapped",
        "status",
        "last",
        "interrupt",
        "spawn-without-model",
    }
)


def _agent_call(client: HostSDKClient, action: str) -> str:
    os.environ[HOST_SDK_SOCKET_ENV] = str(client.path)
    from meiva import agents

    if action.startswith("alias-status:"):
        return agents.get_status(action.removeprefix("alias-status:")).uuid
    match action:
        case "list":
            return str([row.alias for row in agents.list_agents(limit=1).agents])
        case "list-unwrapped":
            page = agents.list_agents(query=["42"])  # pyright: ignore[reportArgumentType] - SDK adapts singleton strings
            return str(page.agents.pop().alias)
        case "status":
            return agents.get_status(42).status
        case "last":
            return str(agents.get_last_message(42).text)
        case "spawn-without-model":
            return str(agents.spawn(config_overlay={"harness": "codex"}, label="worker"))
        case _:
            return str(agents.interrupt(42, "fixture reason"))


def _self_call(client: HostSDKClient, action: str) -> str:
    os.environ[HOST_SDK_SOCKET_ENV] = str(client.path)
    from meiva import self as agent_self

    if action == "timeline":
        return str(len(agent_self.timeline().items))
    letter = " \nGoal: transfer this turn. \u72b6\u6001\r\n" * 800
    _ = agent_self.restart(
        letter, config_overlay={"harness": action.removeprefix("restart:"), "llm_model": "fixture"}
    )
    return "queued"


def main() -> None:
    client = HostSDKClient(Path(sys.argv[1]))
    target = UUID(sys.argv[2])
    for line in sys.stdin:
        try:
            action = line.strip()
            if action.startswith("wire:"):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                    channel.settimeout(SDK_SLOW_TIMEOUT_SECONDS)
                    channel.connect(str(client.path))
                    channel.sendall(action.removeprefix("wire:").encode() + b"\n")
                    with channel.makefile("r") as response:
                        reply = response.readline().strip()
            elif action == "identity":
                reply = str(client.identity().agent)
            elif action.startswith("schedule-send"):
                client.send_from_schedule(
                    43 if action.endswith("-remote") else 42, "tick", operation_key=str(uuid4())
                )
                reply = "delivered"
            elif action == "spawn-flexible":
                reply = str(
                    client.spawn(
                        SpawnAgent(
                            harness=Harness.CODEX,
                            model="gpt-6.3-astra",
                            reasoning_effort="xhigh",
                            label="worker",
                        )
                    ).agent
                )
            elif action == "set_steps":
                reply = _set_steps(client)
            elif action == "timeline" or action.startswith("restart:"):
                reply = _self_call(client, action)
            elif action in _AGENT_CALLS or action.startswith("alias-status:"):
                reply = _agent_call(client, action)
            else:
                content = " " if action == "send-blank" else "stale host write"
                client.send(target, content, operation_key="stale-host")
                reply = "delivered"
        except (HostSDKError, ValueError) as exc:
            reply = str(exc)
        _ = sys.stdout.write(reply + "\n")
        _ = sys.stdout.flush()


if __name__ == "__main__":
    if sys.argv[1] == "--as-child":
        # Stands in for a provider CLI that runs the caller as its background sub-agent or shell.
        nested = [sys.executable, "-I", __file__, sys.argv[2], sys.argv[3]]
        raise SystemExit(subprocess.run(nested, check=False).returncode)  # noqa: S603 — own script
    main()
