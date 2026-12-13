from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    outcome_path = Path(sys.argv[1])
    mode = sys.argv[2]

    if mode == "grandchild_worker":
        time.sleep(0.25)
        _ = outcome_path.with_suffix(".marker").write_text("escaped", encoding="utf-8")
        return 0

    run_id = int(sys.argv[3])
    gate_fd = int(sys.argv[4])
    token = os.read(gate_fd, 1)
    if token != b"\x01":
        return 2

    if mode == "ok":
        _ = outcome_path.write_text(
            json.dumps({"ok": True, "returncode": 0, "timed_out": False, "run_id": run_id}) + "\n",
            encoding="utf-8",
        )
        return 0
    if mode in {"known_failure", "mismatched_failure"}:
        _ = outcome_path.write_text(
            json.dumps({"ok": False, "returncode": 23, "timed_out": False, "run_id": run_id})
            + "\n",
            encoding="utf-8",
        )
        return 23 if mode == "known_failure" else 1
    if mode == "silent_ok":
        return 0
    if mode == "grandchild_hang":
        _ = subprocess.Popen(  # noqa: S603
            [sys.executable, __file__, str(outcome_path), "grandchild_worker"]
        )
        time.sleep(1.0)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
