# Host configuration composition

One host boot provides the host policy as values read once (capacity, cache bounds, model override, registration lifetime, stall bounds, checkpoint interval), the default reader and clock factory the base slice and context APIs still take, machine identity, plugin configuration authority and the process home. A changed cluster configuration reaches the host with its next start; the home is handed to the host, which hands it to the termination cleanup. A profile-restricted process defers construction of the all-domain Settings view until the authority needs it. Logging initialization closes the supplied clients on failure while preserving the primary exception.

The daemon installs the SDK surface once. Each runtime lazily loads its own registry from the selected plugin faces. The first Native admission creates the Native graph and saver and retains them for the life of the process. Native invocations settle their results without re-entering the graph. External admissions use the External preparation registry and the provider record. A plugin change still causes a host restart.

The root supplies handoff stamping as a separate required `TimestampSource` resource to `AgentHost`; an admitted activation or new handoff note mints one pure `TimestampPolicy`. A stopped settlement or existing end-note receipt does not observe the clock. It is not a field in `HostPolicy`. The existing default reader and clock factory remain legacy collaborators, so the whole host policy is not a pure configuration value.

`stored_config.py` owns the per-turn `StoredConfig` row and its configuration fingerprint. Wake screening reads the row without importing runtime construction, model wiring or agent process boot. The host still re-reads the database row each turn; a changed fingerprint rebuilds its cached runtime. This import boundary does not change the configuration snapshot contract: the row remains a mutable dataclass and retains its supplied maps and nested references. Model admission resolves the stored overlay over the birth configuration and requires a non-blank model pin. Registered replacements are normalized in the resolved pins without rewriting the stored maps. `display_to_user` is read alongside the row to choose between the host's `HarnessOomPolicy` tiers (`MEIVA_HARNESS_OOM_SCORE_ADJ` vs `MEIVA_HARNESS_HIDDEN_OOM_SCORE_ADJ`) when launching a new external harness session, without invalidating warm runtime fingerprints on visibility toggles.

The fingerprint keeps overlay and birth maps in separate slots, distinguishes absent maps from empty maps, sorts JSON keys and preserves `default=str` coercion for non-JSON decoded scalars. It is evaluated from the row's current maps on each access. The mutable row is not a deeply frozen configuration value.

The understanding operation root is `services/agent_runner/understanding/`: it retains the concrete boot
owner inside that root and captures the configured hierarchy model, cadence, correction budgets and rendering
values at their existing decision points. No field-reader bundle crosses into base history.
A job's two rendering phases remain independent, cadence is re-read under its lease, and each
rebuild horizon checks policy again. This preserves explicit owner updates without adding an
automatic configuration-file reload channel.
