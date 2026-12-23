### Secrets reference

Model provider and capability keys live in the host credentials file named by `host.json`
(`credentials_file`; mode `0600`, owned by the host user; raw `NAME=value` lines from the
allowlist in `meiva/support/credentials.py`). Fill the model provider key(s) your selected agent
model needs, plus the capability keys for the features you want. A missing capability key makes
that capability unavailable. The host validates the file at
boot. SDK consumers load credentials when they first need a key. The
process table in `base/host/env/processes.py` defines child environments
with OS keys and launch facts. Desktop auto-login reads the unified
`<host_home>/meiva.token` file.

| Key | Enables | Needed when |
|---|---|---|
| `DEEPSEEK_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | the chat model | the agent's selected model uses that provider — `deepseek-*` / `claude-*` / `gpt-*` |
| `GLM_API_KEY` / `MIMO_API_KEY` / `MOONSHOT_API_KEY` / `XAI_API_KEY` / `DASHSCOPE_API_KEY` | the chat model | the agent's selected model uses that provider — `glm-*` / `mimo-*` / `kimi-*` / `grok-*` / `qwen*` |
| `GEMINI_API_KEY` | any gemini-* model, including the one `meiva.understand` uses for PDF, audio and video | whenever a gemini-* model is configured for an agent, or an agent calls `meiva.understand` on media |
| `BRAVE_API_KEY` | `meiva.web.search` | you want web search |
| `JINA_API_KEY` | `meiva.web.fetch` (higher rate limit) | optional — empty = anonymous tier |

### Host credentials

All Class-1 authentication — browser login, local user API, CLI, peer RPC/deploy,
and shared `memory-search` — uses the single `<host_home>/meiva.token` file
(identical on every host in the Fleet). Keep it private to the host home, never
in shell
history, command arguments, or logs. The agent-host deployer neither mints nor rotates credentials.

Credential rotation is a separate authorized operation.
