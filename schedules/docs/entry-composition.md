# Schedule entry composition

Single-round scripts open their schedule SDK context from the launch environment. A script run by hand owns a fresh entry: `open_schedule_entry` (in `schedules/jobs/entry.py`) opens process logging and calls `fresh_schedule_entry(image=..., home=...)` with the commit this process loaded and the home the script's entry resolved, values the caller supplies. The fresh entry owns ConfigBoot and the client set assembled by `meiva.boot.clients_over` with the entry's explicit home and random generator; the set carries no database. It binds an SDK context with that boot's clock factory and restores the previous context on exit. A primary callback failure survives a secondary client-close failure; normal close failure remains visible.

The shared SDK client factory owns lazy Gateway HTTP, retry/deadline readers, Redis, MCP clients and the telemetry pipeline. A quiet entry builds none of their connections or writers; the explicit home also selects the MCP daemon socket.

The entry is the only place a script reads the world. Its `__main__` block reads `MEIVA_SCHEDULE_ID` (validated by `parse_schedule_id`), the operator's report-recipient variable (validated when the recipient is built), the cluster timezone (`cluster_timezone()`, once), the home it runs under (`resolve_meiva_home()`, once) and the start time, and hands them down as values. Nothing below the entry reads the environment, the settings or the clock to decide what to do.

Executable evidence: `schedules/tests/test_entry.py` (writer lifetime, gateway clients, schedule provenance, borrowed inputs) and `schedules/tests/test_scripts_entry.py` (every script imports from a materialized copy and executes one round as `__main__`).

The model tracker's checker runs through `base.host.proc.run_bounded`: its timeout stops the checker and its retained descendants before reporting the failure to the configured recipient. `schedules/tests/test_model_update_tracker.py` covers the descendant with a real sleeping child and a native birth receipt.
