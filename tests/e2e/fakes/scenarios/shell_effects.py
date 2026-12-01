from __future__ import annotations

from pathlib import Path

from tests.e2e.fakes.scenario_recording import RecordingModel, exec_call, say, scratch_root


def sandbox() -> Path:
    return scratch_root("shell")


def build_background(model: str, *, agent_id: int | None) -> RecordingModel:
    code = f"""
import meiva
import time
from pathlib import Path
root = Path({str(sandbox())!r})
start = time.monotonic()
job_id, job_path = meiva.shell.run_background("sleep 5; echo BG-TAIL-MARK; exit 7", name="e2e-background", timeout=120, notify="always")
(root / "background-handle").write_text(f"{{job_id}}\\n{{job_path}}\\n{{time.monotonic() - start}}")
print("background-started", job_id)
"""
    return RecordingModel(
        # meiva:note
        # The wake "noticed" answers is a background exit the caller asked to be told about
        # (`notify="always"`), so this is a reply a user reads, not an unrequested wake.
        agent_id=agent_id,
        script=(exec_call(1, code), say("background started"), say("noticed")),
    )


def build_background_policy(model: str, *, agent_id: int | None) -> RecordingModel:
    code = f"""
import meiva
from pathlib import Path
root = Path({str(sandbox())!r})
success_id, success_path = meiva.shell.run_background("sleep 2; echo POLICY-SUCCESS", name="e2e-success", timeout=120)
failure_id, failure_path = meiva.shell.run_background("sleep 4; echo POLICY-FAILURE; exit 9", name="e2e-failure", timeout=120)
(root / "policy-handles").write_text(f"{{success_id}}\\n{{success_path}}\\n{{failure_id}}\\n{{failure_path}}")
print("policy-jobs", success_id, failure_id)
"""
    # meiva:note
    # "jobs buffered" answers a background exit the caller asked to be told about
    # (`notify="always"`), so it is a reply a user reads, not an unrequested wake.
    return RecordingModel(
        agent_id=agent_id, script=(exec_call(1, code), say("jobs started"), say("jobs buffered"))
    )


def build_session_verbs(model: str, *, agent_id: int | None) -> RecordingModel:
    code = f"""
import meiva
import time
from pathlib import Path
root = Path({str(sandbox())!r})
sid = meiva.shell.sessions.new("e2e-verbs", ttl=120)
(root / "session-id").write_text(str(sid))
meiva.shell.sessions.send(sid, "echo SEND-MARK > " + str(root / "sent") + "; echo CAPTURE-MARK")
deadline = time.monotonic() + 10
while not (root / "sent").exists() and time.monotonic() < deadline:
    time.sleep(0.1)
print("capture-has-mark", "CAPTURE-MARK" in meiva.shell.sessions.capture(sid))
meiva.shell.sessions.send(sid, "echo KEY-MARK > " + str(root / "keys"), enter=False)
meiva.shell.sessions.send_keys(sid, "Enter")
deadline = time.monotonic() + 10
while not (root / "keys").exists() and time.monotonic() < deadline:
    time.sleep(0.1)
print("listed-before", meiva.shell.sessions.list())
print("renewed-until", meiva.shell.sessions.renew(sid, ttl=240).isoformat())
meiva.shell.sessions.kill(sid)
print("listed-after-kill", meiva.shell.sessions.list())
meiva.shell.sessions.new("e2e-extra", ttl=120)
print("kill-all-count", meiva.shell.sessions.kill_all())
print("listed-after-kill-all", meiva.shell.sessions.list())
"""
    return RecordingModel(
        agent_id=agent_id, script=(exec_call(1, code), say("session verbs finished"))
    )


def build_survival(model: str, *, agent_id: int | None) -> RecordingModel:
    root = sandbox()
    create = f"""
import meiva
from pathlib import Path
root = Path({str(root)!r})
sid = meiva.shell.sessions.new("e2e-survivor", ttl=300)
(root / "survivor-id").write_text(str(sid))
meiva.shell.sessions.send(sid, "echo BEFORE-RESTART > " + str(root / "before"))
print("survivor-created", sid)
"""
    probe = f"""
import meiva
from pathlib import Path
root = Path({str(root)!r})
sid = int((root / "survivor-id").read_text())
print("survivor-listed", meiva.shell.sessions.list().get(sid))
meiva.shell.sessions.send(sid, "echo AFTER-RESTART > " + str(root / "after"))
print("survivor-capture", meiva.shell.sessions.capture(sid))
"""
    if (root / "survivor-id").exists():
        return RecordingModel(agent_id=agent_id, script=(exec_call(1, probe), say("survived")))
    return RecordingModel(agent_id=agent_id, script=(exec_call(1, create), say("ready")))


def build_watchers(model: str, *, agent_id: int | None) -> RecordingModel:
    code = f"""
import meiva
import datetime
from pathlib import Path
root = Path({str(sandbox())!r})
launch_id, _ = meiva.shell.run_background(
    "echo LAUNCH-OUTPUT-MARK", timeout=30, name="e2e-launch", notify="always",
)
at = meiva.schedules.at(
    datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=4),
    message="AT-WAKE-MARK", name="e2e-at",
)
cron = meiva.schedules.cron(
    "* * * * *", message="CRON-WAKE-MARK", timezone="UTC", name="e2e-cron",
)
(root / "watcher-ids").write_text(
    f"{{launch_id}} {{at.id}} {{cron.id}}"
)
print("watchers-created", launch_id, at.id, cron.id)
"""
    return RecordingModel(
        agent_id=agent_id, script=(exec_call(1, code), *(say("watcher wake") for _ in range(8)))
    )


def build_watcher_timeout(model: str, *, agent_id: int | None) -> RecordingModel:
    code = f"""
import meiva
from pathlib import Path
session_id, _ = meiva.shell.run_background("sleep 60", timeout=2,
    name="e2e-timeout", notify="always")
Path({str(sandbox() / "timeout-id")!r}).write_text(str(session_id))
print("timeout-watcher", session_id)
"""
    return RecordingModel(
        agent_id=agent_id,
        script=(exec_call(1, code), say("timeout pending"), say("timeout noticed")),
    )


def build_watcher_termination(model: str, *, agent_id: int | None) -> RecordingModel:
    root = sandbox()
    code = f"""
import meiva
import datetime
from pathlib import Path
fire_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=30)
wid = meiva.schedules.at(
    fire_at, message="TERMINATED-WATCHER-MUST-NOT-FIRE",
    name="e2e-terminate", on_owner_terminate="cancel",
)
Path({str(root / "termination-watcher")!r}).write_text(
    f"{{wid.id}}\\n{{fire_at.timestamp()}}\\n"
)
print("termination-watcher", wid)
"""
    return RecordingModel(agent_id=agent_id, script=(exec_call(1, code), say("watcher armed")))


def build_watcher_orphan(model: str, *, agent_id: int | None) -> RecordingModel:
    root = sandbox()
    watcher_code = (
        "import os, signal, time\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        f"with open({str(root / 'orphan-pid.pending')!r}, 'w') as f: f.write(str(os.getpid()))\n"
        f"os.replace({str(root / 'orphan-pid.pending')!r}, {str(root / 'orphan-pid')!r})\n"
        "while True: time.sleep(60)\n"
    )
    code = (
        "import meiva, shlex, sys\nfrom pathlib import Path\n"
        f"script = Path({str(root / 'e2e-orphan.py')!r})\n"
        f"meiva.files.write(str(script), {watcher_code!r})\n"
        "session_id, _ = meiva.shell.run_background(shlex.join([sys.executable, str(script)]), timeout=60, name='e2e-orphan')\n"
        "(script.parent / 'orphan-session').write_text(str(session_id))\n"
        "print('orphan-watcher', session_id)"
    )
    return RecordingModel(agent_id=agent_id, script=(exec_call(1, code), say("orphan guard armed")))
