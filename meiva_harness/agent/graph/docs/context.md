# Harness graph context

The Harness supplies `HarnessContext` with each graph invocation. Nodes use it
for the model handle, the agent's turn settings, extension contributions and
the hosted turn's resource scope. Context copies share their turn's resources
through cancellation and late completion. See [interrupt ownership](interrupt-ownership.md).

Code Mode runs in a disposable child with its own SDK context. The exec
request carries the acting identity. The child validates the envelope, builds
its clients and process roots locally, and binds `meiva.context` for SDK code.
Persistent changes travel through the exec result's state update and the
graph's reducers.

Client connections, operation IDs and the call tally belong to the SDK
execution that uses them. See the
[SDK context decision](../../../../docs/decisions/agents/context/2026-10-09-process-local-sdk-context.md).
