# meiva:note
# A known process group whose members ignore graceful PTY closure.
# meiva:link meiva/support/sessions/pty/docs/pty_sessions/closure-inputs.md

import os
import signal
import sys
import time

signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = os.fork()
if child:
    sys.stdout.write(f"{child}\n")
    sys.stdout.flush()
time.sleep(300)
