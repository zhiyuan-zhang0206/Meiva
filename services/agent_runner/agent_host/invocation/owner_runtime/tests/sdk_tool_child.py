import os
import sys
from pathlib import Path
from uuid import UUID

from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError, SpawnAgent
from base.host.env.agent_env import OWNER_SDK_SOCKET_ENV


def main() -> None:
    client = OwnerSDKClient(Path(sys.argv[1]))
    target = UUID(sys.argv[2])
    for line in sys.stdin:
        try:
            action = line.strip()
            if action == "identity":
                reply = str(client.identity().agent)
            elif action == "spawn-flexible":
                reply = str(
                    client.spawn(SpawnAgent(model="gpt-6.3-astra", reasoning_effort="xhigh"))
                )
            elif action == "set_steps":
                os.environ[OWNER_SDK_SOCKET_ENV] = str(client.path)
                from pydantic import TypeAdapter

                from meiva import ui

                snapshot = ui.set_steps([{"title": "Phase 1", "status": "in_progress"}])
                items = TypeAdapter(list[dict[str, object]]).validate_python(snapshot["steps"])
                reply = str(len(items))
            elif action in {
                "list",
                "status",
                "last",
                "interrupt",
                "spawn-without-model",
                "spawn-cross-fork",
            }:
                os.environ[OWNER_SDK_SOCKET_ENV] = str(client.path)
                from meiva import agents

                match action:
                    case "list":
                        reply = str([row.agent_id for row in agents.list_agents(limit=1).agents])
                    case "status":
                        reply = agents.get_status(42)
                    case "last":
                        reply = str(agents.get_last_message(42))
                    case "spawn-without-model":
                        reply = str(agents.spawn(config_overlay={"harness": "codex"}))
                    case "spawn-cross-fork":
                        reply = str(
                            agents.spawn(
                                prompt="fork me",
                                fork_from=405,
                                machine="company-air",
                                config_overlay={"llm_model": "child-model"},
                            )
                        )
                    case _:
                        reply = str(agents.interrupt(42, "fixture reason"))
            elif action.startswith("workspace "):
                _, name, session = action.split()
                reply = client.read_workspace(name, UUID(session))
            else:
                client.send(target, "stale owner write", operation_key="stale-owner")
                reply = "accepted"
        except (OwnerSDKError, ValueError) as exc:
            reply = str(exc)
        _ = sys.stdout.write(reply + "\n")
        _ = sys.stdout.flush()


if __name__ == "__main__":
    main()
