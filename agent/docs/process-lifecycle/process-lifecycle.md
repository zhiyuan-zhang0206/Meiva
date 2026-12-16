# Hosted Lifecycle Boundaries

An agent is a durable identity, not an OS process. The host schedules its turns;
idle has no task. Native restart replaces the agent's runtime incarnation and
cached runtime while retaining its ID, checkpoint, workspace and shells.
Agent release reclaims the agent's runtime resources and cancels its unfinished schedules.

The host process has its own health, shutdown and crash recovery. It must finish
checkpoint and resource settlement before a normal maintenance stop can report
success. Explicit force can interrupt execution but cannot promise persistence
of an arbitrary in-flight external effect.

The authoritative contracts are [Agent Lifecycle](../lifecycle.md),
[Re-entry Paths](reentry-paths.md) and
[Host-local Runtime](../../../services/agent_runner/agent_host/lifecycle/docs/host-local.md).
