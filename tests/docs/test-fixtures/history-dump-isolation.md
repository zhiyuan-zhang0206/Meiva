# History-dump test isolation

History dumping defaults on in production. The test helper
`base.host.env.tests.configuration.defaults()` pins `history_dump_enabled=false`
(and a short 60s `exec_timeout_seconds`) for the suite, while the production
defaults live in `base.host.env.agent_slices.AGENT_SETTING_DEFAULTS`. Keeping
ordinary compaction tests off preserves their exact summary tails without extra
dump notes or JSONL files. History feature tests pass an enabled `HistoryDump`
value or their own runtime slices for each scenario.
