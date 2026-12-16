# Explicit service selection

`service_selection.py` resolves one explicit service selection — exactly one of
`--all-services`, `--only-service NAME…` or `--disable-service NAME…` — into the
set of services a start skips. Nothing is written to the home: a later start never
reuses an earlier start's choice, and naming no selection is a usage error
(lifecycle CLI choices are always explicit; see [CLI argument discipline](../../../../docs/conventions/engineering/cli-argument-discipline.md)).

This selection was the command line of the legacy cluster lifecycle CLI's start,
restart, converge and observability on/off verbs. That CLI was retired, and nothing
in the current tree calls `service_selection.py` outside its own tests. Hosts are
now deployed by the agent-host deployer (`python -m scripts.host_ops.host_deploy --help`).

`base/deploy/lifecycle/tests/test_service_selection.py` proves each explicit form,
the refusal of zero or several forms, and the refusal of unknown names.
