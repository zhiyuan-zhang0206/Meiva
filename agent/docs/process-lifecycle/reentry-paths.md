# Agent Re-entry Paths

A message can wake an idling agent on its home runner. The agent keeps its ID,
conversation and workspace. Sidebar visibility is independent of admission.
A provider recovery halt blocks background wakes. Eligible new operator input
can retry under the recovery rules, including any required credential checks.

- `meiva agents restart <id>` queues a durable restart. The host claims it at a
  turn boundary, flushes the checkpoint and releases the current incarnation.
  The successor uses the same identity, workspace and persistent shells.
- `meiva agents release <id>` reclaims runtime resources, cancels unfinished
  owned schedules and leaves the same identity available for future messages.
- A crash records diagnostics and returns the agent to idling. Subsequent
  admission starts from the durable checkpoint and available inbox work.
  Interrupted compact or native cancel remains held when completion is unknown.
- A host restart, such as the agent-host deployer's `host activate` or
  `host rollback` (`python -m scripts.host_ops.host_deploy`), sends the host a
  SIGTERM, and the host drains running turns with durable restarts.
  An unfinished turn can continue from its checkpoint with a continuation note.

Related [Agent Lifecycle](../lifecycle.md) and
[Agent-host graceful exit](../../../services/agent_runner/agent_host/lifecycle/docs/graceful-exit.md).
