# History-dump test isolation

History dumping defaults on in production via the agent setting owner constant.
The
test helper `base.host.env.tests.configuration.defaults()` pins
`history_dump_enabled=false` (and a short 60s `exec_timeout_seconds`) for the
suite, while production defaults live in `base.host.env.agent_slices.AGENT_SETTING_DEFAULTS`.
Tests that exercise ordinary compaction pass an explicitly disabled `HistoryDump`
through the owner's injection seam (`agent__history_dump_enabled=False`) in
their runtime slices, which keeps their exact summary tails free of extra dump
notes and JSONL files. History feature tests pass an enabled `HistoryDump`
value or their own runtime slices for each scenario; the production default
stays on.
