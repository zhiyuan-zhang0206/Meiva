"""What a cutover does to the running host before it activates a release: drain it, copy host.db.

Both steps run the staged release's venv against the live host home and fail closed: a refusal
raises before the cutover script flips `current`, so nothing was changed.
"""

from __future__ import annotations

import shlex
from typing import Final

from .fleet_config import FleetHostTarget
from .plist import ShellRun

# Drain exit codes. Proceed: 0 drained, 3 still running on a host that settles them on SIGTERM,
# 4 no listener on the local port (the host is not running). Refuse: 6 still running on a host
# with no quiesce route, and every other code (5 quiesce failed, 1 the snippet raised, 255 ssh).
_DRAIN_PROCEED: Final[frozenset[int]] = frozenset({0, 3, 4})
# Runs under the staged release's venv against the running host's config, full or shrunk.
_DRAIN_PY: Final[str] = """\
import json, sys, time, urllib.error, urllib.request
from pathlib import Path
from services.agent_runner.agent_host.invocation.host_runtime.config import read_local_token
from services.agent_runner.host_deploy.contracts import resolve_host_config_path
from services.agent_runner.host_deploy.node_deploy import (
    count_running_turns, running_host_local_endpoint)
home, wait = Path(sys.argv[1]), float(sys.argv[2])
config = resolve_host_config_path(home)
port, token_file = running_host_local_endpoint(config)
head = {"Authorization": "Bearer " + read_local_token(token_file, home=home)}
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/host-local/quiesce", json.dumps({"timeout_s": wait}).encode(), head)
try:
    body = json.load(urllib.request.urlopen(req, timeout=wait + 10))
except urllib.error.HTTPError as err:
    if err.code != 404:
        print(f"quiesce returned HTTP {err.code}")
        sys.exit(5)
    end = time.monotonic() + wait
    while count_running_turns(home, config) > 0 and time.monotonic() < end:
        time.sleep(1)
    sys.exit(6 if count_running_turns(home, config) > 0 else 0)
except urllib.error.URLError as err:
    print(f"quiesce failed: {err.reason}")
    sys.exit(4 if isinstance(err.reason, ConnectionRefusedError) else 5)
except OSError as err:
    print(f"quiesce failed: {err}")
    sys.exit(5)
print(json.dumps(body))
sys.exit(0 if body.get("drained") else 3)
"""

# An online backup (the host may still be serving) into a fresh copy, then `quick_check` on that
# copy: a recovery point that was never verified is not one.
_BACKUP_PY: Final[str] = """\
import sqlite3, sys
from contextlib import closing
from pathlib import Path
from services.agent_runner.host_deploy.fs_ops import sqlite_backup
source, copy = Path(sys.argv[1]), Path(sys.argv[2])
sqlite_backup(source, copy, darwin=sys.platform == "darwin")
try:
    with closing(sqlite3.connect(f"{copy.absolute().as_uri()}?mode=ro", uri=True)) as conn:
        rows = conn.execute("PRAGMA quick_check").fetchall()
except sqlite3.DatabaseError as err:
    rows = [(str(err),)]
sys.exit(None if rows == [("ok",)] else f"quick_check of the copy: {rows[:5]}")
"""


def _release_python(release: str) -> str:
    q = shlex.quote
    return f"cd {q(release)} && PYTHONPATH={q(release)} {q(release)}/.venv/bin/python"


def drain_host(run: ShellRun, target: FleetHostTarget, release: str) -> int:
    """Quiesce the running host and wait for its turns; fail closed on any undefined outcome."""
    q, wait = shlex.quote, target.drain_timeout_s
    rc, out = run(f"{_release_python(release)} -c {q(_DRAIN_PY)} {q(target.host_home)} {wait} 2>&1")
    if rc in _DRAIN_PROCEED:
        return rc
    no_route = "host has running turns and no quiesce route"
    reason = no_route if rc == 6 else f"drain did not reach a defined outcome (exit {rc})"
    raise RuntimeError(f"{reason}; nothing was changed: " + out.decode(errors="replace")[-400:])


def backup_host_db(run: ShellRun, target: FleetHostTarget, release: str, rid: str) -> str:
    """Copy `state/host.db` into `state/backups/cutover-<rid>/` and verify the copy; return its path.

    Per-agent `agent.db` files are not copied: the host is their sole writer and their migrations
    are fix-forward, so a rollback never needs a pre-migration copy, and copying every one of them
    would dominate the cutover.
    """
    q, state = shlex.quote, f"{target.host_home}/state"
    copy = f"{state}/backups/cutover-{rid}/host.db"
    script = f"{_release_python(release)} -c {q(_BACKUP_PY)} {q(f'{state}/host.db')} {q(copy)} 2>&1"
    rc, out = run(script)
    if rc != 0:
        detail = out.decode(errors="replace")[-400:]
        raise RuntimeError(f"host.db backup failed (exit {rc}); nothing was changed: {detail}")
    return copy
