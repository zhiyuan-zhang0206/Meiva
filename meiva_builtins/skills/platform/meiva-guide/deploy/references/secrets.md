### Secrets reference

`.env.example` is grouped the same way. Fill the model provider key(s) your
your selected agent model needs, plus the capability keys for the features you want — a missing
capability key does not block start, it just makes that one feature raise when an
agent reaches for it.

| Key | Enables | Needed when |
|---|---|---|
| `DEEPSEEK_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | the chat model | the agent's selected model uses that provider — `deepseek-*` / `claude-*` / `gpt-*` |
| `GLM_API_KEY` / `MIMO_API_KEY` / `MOONSHOT_API_KEY` / `XAI_API_KEY` / `DASHSCOPE_API_KEY` | the chat model | the agent's selected model uses that provider — `glm-*` / `mimo-*` / `kimi-*` / `grok-*` / `qwen*` |
| `GEMINI_API_KEY` | any gemini-* model, including one configured for `meiva.understand` (`MEIVA_UNDERSTAND_{PDF,AUDIO,VIDEO}_MODEL`) | whenever a gemini-* model is configured for an agent or an understand type |
| `BRAVE_API_KEY` | `meiva.web.search` | you want web search |
| `JINA_API_KEY` | `meiva.web.fetch` (higher rate limit) | optional — empty = anonymous tier |
| `MEIVA_TRACE_ENABLED` | record OTel spans and send them to the local collector sidecar | optional — on by default (network-free) |

### `MEIVA_CLUSTER_SECRET` — the cluster control credential

One URL-safe token per cluster, minted at install and never rotated by a
re-install. It is the gateway's human bearer (API, one-time login tickets) and stays on
the gateway: services, agents and remote units present their write
generation's machine API token instead (`MEIVA_API_TOKEN`), which the gateway
admits for the active generation only, and a runner's `/ops` accepts only its
generation's tokens. It does not authenticate Postgres, PgBouncer, or Redis:
the internal data plane always authenticates with its own credentials,
whatever the bearer, nor the logical backups: their passphrase is minted and
pinned at birth (`$MEIVA_HOME/backups/logical-backup.passphrase`, keep it with the
backup keys). The config API refuses to write it. The telemetry token is an
independent random value, not derived from the secret, and the web login password is separate.

Postgres application logins are write generations recorded in the gateway's
private `$MEIVA_HOME/db-authority/`: one gateway and one runner login inheriting
the `NOLOGIN` groups `meiva_gateway` / `meiva_runner`. The schema owner is `NOLOGIN`
and the gateway `.env` holds only the credential-free endpoint. A remote runner
receives the runner login, its API token and the (independent, randomly minted)
telemetry token only in a sealed capability bundle the gateway operator issued for that
unit through the legacy cluster lifecycle CLI (the login and token are shared by every
runner unit of the generation), installed into its private `$MEIVA_HOME/db-authority/`;
bootstrap never serves a database login or the human secret. Runner Redis has the independent `MEIVA_REDIS_PASSWORD`, embedded
only in the bootstrap URL; Redis `default`/`requirepass` uses
`MEIVA_REDIS_ADMIN_PASSWORD`, file-only on the gateway. A remote-managed plane
keeps its provider URLs and `MEIVA_RUNNER_DB_PASSWORD` for its gateway-local
agents; it has no write generation to issue to remote runners.

Every gateway home got a control-plane secret when the legacy cluster lifecycle
CLI initialized it, and the gateway refused to start without one. A home serving
the gateway had its secret minted automatically and kept it on the gateway; a
runner-only home held no bearer and received a capability bundle instead (a runner
home recording `MEIVA_CLUSTER_SECRET` was refused). That CLI was retired, and with it
home initialization, start, capability-bundle issue and install, and setting the web
UI login password from the command line. The agent-host deployer
(`python -m scripts.host_ops.host_deploy`) neither mints nor rotates these
credentials.

Do not copy a new environment template over a generated `.env`. Credential
rotation is a separate authorized operation.

Runner bootstrap serves the Redis runtime credential and no database login or
human secret; the gateway's database authority store, human bearer and
Redis-admin credential remain private to it.

### Manual `.env` copies

The automatic writer snapshots a unit's `.env` into `$MEIVA_HOME/backups/env/`
and prunes that rolling history itself (`base/host/env/dotenv_file.py`), so that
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
