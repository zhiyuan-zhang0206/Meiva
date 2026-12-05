import sys

from base.deploy.schema.tests.schema_gate import run_child
from base.host.tests.daemon_shutdown_child import send_sigterm_on_health_detach
from services.derived.labeler import daemon

if __name__ == "__main__":
    if sys.argv[1:] == ["--signal-during-health-close"]:
        send_sigterm_on_health_detach()
        daemon.main()
    else:
        run_child(daemon)
