import sys
from pathlib import Path
from uuid import UUID

from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError


def main() -> None:
    client = OwnerSDKClient(Path(sys.argv[1]))
    target = UUID(sys.argv[2])
    for line in sys.stdin:
        try:
            action = line.strip()
            if action == "identity":
                reply = str(client.identity().agent)
            elif action.startswith("workspace "):
                _, name, session = action.split()
                reply = client.read_workspace(name, UUID(session))
            else:
                client.send(target, "stale owner write", operation_key="stale-owner")
                reply = "accepted"
        except OwnerSDKError as exc:
            reply = str(exc)
        _ = sys.stdout.write(reply + "\n")
        _ = sys.stdout.flush()


if __name__ == "__main__":
    main()
