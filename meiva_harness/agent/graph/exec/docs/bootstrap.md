# Execution Child Bootstrap Ownership

The formal `meiva_harness.agent.execution.child` interpreter entry owns its SDK bootstrap.
It validates the request before installing features and takes everything else from
the request's launch block: the machine, the Clock, the event clients and the agent's
settings (`LaunchedFields`), so it reads no configuration plane or `.env`. Package import does not install a second owner for
this entry. Bare agent-launched Python retains its existing import-time feature
surface contract; a request-path environment value alone cannot select the
formal execution posture.

The `meiva_harness.agent.graph.exec` package initializer imports no graph or LM machinery:
the child must be able to import `meiva_harness.agent.execution.protocol` before user code without loading
the node stack. `meiva_harness/agent/tests/execution/test_lazy_child_imports.py` checks this
lightweight import boundary. Keep `meiva_harness.agent.execution.child` recognizable as a
`python -m` process entry when tracing callers; another checkout's parent can
name it without a Python import in that parent's source.

## Direct-child test premises

The child's signal handlers belong to `main()` alone: the entry installs them
before anything else and `run_child` does not install them again. A real child
whose request file is a pipe nobody writes shows that a SIGTERM during boot
becomes a catchable `TimeoutError` and a crash envelope.

`meiva_harness/agent/tests/execution/test_exec_child.py` launches the real interpreter entry
with a private home and request/result files. It tests the child's envelopes,
runtime SDK tally and config/state round trips; parent orchestration is separate.
The eager-config failure case pins eager boot and
supplies a runner-profile database URL so authority validation does not mask the
intended timeout-settings failure. The lite case removes both boot overrides
and uses an invalid boot-path timezone. Both must report failure before user code.

Help tests declare machine identity in the private home's `.env`, since an
inherited identity without that declaration is dropped. Overlay-order is
shown by real children: framework configuration applies before feature loading
and feature configuration afterward (the probe feature's pinned marker reaches the
child), and the installed surface then receives the additive SDK disables and
the eval isolation, observed as namespaces that are unavailable to agent code.

The direct-child helper's explicit launcher environment is a complete selected
baseline, copied before child fields are added. An empty mapping stays empty;
only a missing baseline selects a copy of the test process environment. Eager
and lite failure cases remove their boot/fetch overrides on that private copy,
not in the test process, and verify helper augmentation leaves the input intact.
Their real interpreter entry, error kinds and pre-code failure assertions remain.
