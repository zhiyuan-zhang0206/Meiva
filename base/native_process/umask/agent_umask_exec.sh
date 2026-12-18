#!/bin/sh
# Start the program named by MEIVA_AGENT_UMASK_TARGET under the agent-child umask (see masks.py).
# The variable is removed first so the program's own children never see it.
umask 022
target=${MEIVA_AGENT_UMASK_TARGET:?MEIVA_AGENT_UMASK_TARGET is not set}
unset MEIVA_AGENT_UMASK_TARGET
exec "$target" "$@"
