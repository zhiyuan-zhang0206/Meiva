from __future__ import annotations

# meiva:note
# The variable a session's handle travels in. The plaintext handle exists only in the
# child's environment: the registration document keeps its sha256, so a reader of
# `$MEIVA_HOME` cannot take over a live session, and no file inside the workspace
# carries a credential the sandbox would refuse to write.
# meiva:link base/lm/harness/docs/harness.md
HANDLE_ENV = "MEIVA_HARNESS_HANDLE"
