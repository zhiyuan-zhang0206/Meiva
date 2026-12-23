# Agent Re-entry Paths

A message can wake an idling agent on its home runner. The agent keeps its ID,
conversation and workspace. Sidebar visibility is independent of admission.
A provider recovery halt blocks background wakes. Eligible new user input
can retry under the recovery rules, including any required credential checks.

- A release reclaims runtime resources, cancels unfinished
  owned schedules and leaves the same identity available for future messages.
- A crash records diagnostics and returns the agent to idling. Subsequent
  admission starts from the durable checkpoint and available inbox work.
  Interrupted compact or Meiva Harness cancel remains held when completion is unknown.
- A host restart, such as `meiva update` activating a release, sends the host a
  SIGTERM, and the host ends running turns. The next host delivers one System Note for
  each turn that was cut short; a crash or a hard kill leaves the same note.

Related: [Agent Lifecycle](../lifecycle.md).
