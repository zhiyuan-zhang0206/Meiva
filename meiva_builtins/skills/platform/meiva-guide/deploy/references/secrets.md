### Secrets reference

Model provider and capability keys live in the host credentials file named by `host.json`
(`credentials_file`; mode `0600`, owned by the host user; raw `NAME=value` lines from the
allowlist in `base/host/credentials.py`). Fill the model provider key(s) your selected agent
model needs, plus the capability keys for the features you want — a missing capability key does
not block start, it just makes that one feature raise when an agent reaches for it. The host
reads the file once at boot, hands each child only the credential names it needs in its launch
spec, and never logs values. `~/.meiva/.env` is not read by any process; the one final migration
deletes stale copies. Desktop auto-login also reads `MEIVA_CLUSTER_SECRET` from this file for
local login; the host never hands that name to a child process.

| Key | Enables | Needed when |
|---|---|---|
| `DEEPSEEK_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | the chat model | the agent's selected model uses that provider — `deepseek-*` / `claude-*` / `gpt-*` |
| `GLM_API_KEY` / `MIMO_API_KEY` / `MOONSHOT_API_KEY` / `XAI_API_KEY` / `DASHSCOPE_API_KEY` | the chat model | the agent's selected model uses that provider — `glm-*` / `mimo-*` / `kimi-*` / `grok-*` / `qwen*` |
| `GEMINI_API_KEY` | any gemini-* model, including the one `meiva.understand` uses for PDF, audio and video | whenever a gemini-* model is configured for an agent, or an agent calls `meiva.understand` on media |
| `BRAVE_API_KEY` | `meiva.web.search` | you want web search |
| `JINA_API_KEY` | `meiva.web.fetch` (higher rate limit) | optional — empty = anonymous tier |

### Host credentials

Hosts authenticate each other with the shared cluster bearer token (peer RPC and peer
deploy) and bearer tokens; the host's private `node-gateway.token` file is the operator
token for local `/api/*` access. Keep these files private to the host home, never in shell
history, command arguments, or logs. The agent-host deployer
(`python -m scripts.host_ops.host_deploy`) neither mints nor rotates credentials.

Do not copy a new environment template over a generated `.env`. Credential
rotation is a separate authorized operation.

### Manual `.env` copies

The automatic writer snapshots a unit's `.env` into `$MEIVA_HOME/backups/env/`
and prunes that rolling history itself, so that
history needs no housekeeping from you. A copy you take before opening the file
by hand is different: nothing reads it, nothing prunes it, and it accumulates.

- Name it after what changed and the day, in the host clock:
  `cp .env .env.bak-<what>-<YYYYMMDD>`.
- Keep the **three most recent** copies per home. Older ones are deleted once they
  pass **90 days**, by name, one file at a time; the single earliest copy is kept
  as an anchor even then.
- These files are rollback material, never a working file. No code path reads
  `.env.bak*` or `.env.pre-*`, so a backlog of them is hygiene rather than risk —
  and never a reason to schedule a credential rotation.
