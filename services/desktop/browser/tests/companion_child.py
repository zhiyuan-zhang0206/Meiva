"""Stand-in for the MCP companion process: `exit` leaves at once, `sleep` idles, `stubborn` ignores SIGTERM."""

from __future__ import annotations

import signal
import sys
import time

if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "exit":
        raise SystemExit(0)
    if mode == "stubborn":
        _ = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _ = sys.stdout.write("ready\n")
        sys.stdout.flush()
    time.sleep(60)
