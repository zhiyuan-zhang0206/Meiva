import sys
from pathlib import Path
from uuid import UUID

from base.agents.incarnation.owner_sdk import OwnerSDKClient, OwnerSDKError


def main() -> None:
    client = OwnerSDKClient(Path(sys.argv[1]))
    target = UUID(sys.argv[2])
    for line in sys.stdin:
        try:
            if line.strip() == "identity":
                reply = str(client.identity().agent)
            else:
                client.send(target, "stale owner write", operation_key="stale-owner")
                reply = "accepted"
        except OwnerSDKError as exc:
            reply = str(exc)
        _ = sys.stdout.write(reply + "\n")
        _ = sys.stdout.flush()


if __name__ == "__main__":
    main()
