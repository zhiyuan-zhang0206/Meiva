# Codex session environment

Authentication is the machine's `codex login` (ChatGPT subscription). The CLI
prefers an API key found in its environment over the login stored in
`~/.codex/auth.json`, so an inherited key — a cluster-pinned one reaches every agent
process — silently moves a subscribed session onto per-token billing with no plan
quota. `base/host/env/processes.py` owns the closed external-CLI recipe and the
per-harness ambient-auth table; the closed closure for Codex *removes*
`OPENAI_API_KEY`, `CODEX_API_KEY`, `CODEX_ACCESS_TOKEN` and `CODEX_HOME` so the CLI
keeps its default config home under the user account `HOME`. Removal, not an empty
value: the CLI asks whether the variable is present, and an empty string is still
present (the Claude CLI treats an empty value as absent, which is why that adapter
blanks instead). Meiva supplies no API-key mode: the session uses the CLI's own
stored login only.

`CodexSession`, the `resolved_binary` helper in `transport.py` and `StdioAppServer` require an
explicit environment mapping. The host builds the closed `EXTERNAL_CLI` recipe once and passes
the per-session closed view (recipe plus SDK tool/desktop-MCP launch facts) to the session,
which hands the mapping to the transport without inheriting the starting process's later
environment. An explicitly empty transport environment stays empty. HOME, MEIVA_NODE_HOME,
MEIVA_HOME, MEIVA_PYTHON, PATH and registration values otherwise pass through to the CLI and
its descendants across both `thread/start` and `thread/resume`
(`shell_environment_policy.inherit = "all"`).

Executable discovery remains a separate resource operation in the shared
`harness_binaries` owner: a missing PATH retains its existing host lookup, and
installation directories remain relative to the user home. Requiring the session
environment does not change that discovery contract or the other harness adapters.
