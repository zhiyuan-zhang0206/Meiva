# Hosted harness sessions

Meiva Multi-Harness Runtime supervises provider sessions independently of the Meiva Harness graph.
External CLI adapters expose lifecycle operations, input injection and a resident event
stream. Each provider owns its own conversation, including turns it starts while the
inbox is idle.

Meiva Harness initializes its graph and checkpoint store in its own child process. It
runs successive turns using its sealed checkpoint chain. MMHR reads the sealed checkpoint
or the external CLI record to project a turn and settle its inputs.

See [hosted harness sessions](../../../../base/lm/harness/docs/host-turn.md) for the host's
input, projection and lifecycle contracts. See
[the harness capability boundary](harness-capability-boundary.md) for the user-facing APIs.
