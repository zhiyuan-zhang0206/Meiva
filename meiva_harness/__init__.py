"""The Meiva Harness (MH): Meiva's own agent loop as its own process.

The process reads a closed launch spec, speaks the Agent Runtime Protocol over stdio, owns
``<MEIVA_HOME>/harness/state/agents/<uuid>/meiva_harness.db`` and exits once its stdin queue is drained. The host
spawns it through ``MeivaHarnessDriver`` and only reads its record.
"""
