"""An ACP peer that fails as its argument says."""

from __future__ import annotations

import sys
import threading

from base.lm.harness.session.acp.tests.load_stdio import frame, read


def main() -> None:
    how = sys.argv[1]
    initialized = frame(id=read("initialize")["id"], result={"protocolVersion": 1})
    if how == "silent":
        threading.Event().wait()
    if how == "too-deep":
        _ = sys.stdout.write("[" * 200_000 + "]" * 200_000 + "\n")
    if how == "refused-request":
        _ = sys.stdout.write(frame(id="ask", method="client/unknown") + initialized)
    if how == "cut-off":
        _ = sys.stdout.write(initialized + initialized[:-9])
    sys.stdout.flush()
    sys.exit(7)


if __name__ == "__main__":
    main()
