# Claude harness adapter

`base/lm/harness/claude/` drives one `claude` CLI process directly over
bidirectional `stream-json` stdio and turns it into a turn engine. It is not a
LangChain chat model and not a provider plugin: the CLI runs an agentic loop with
real tool calls, a resumable transcript and a subscription-backed quota.

The shared half — events, handoff, registry, process probe — lives in
[Provider harness](../../docs/harness.md). This adapter owns only what the Claude CLI
protocol decides differently from another provider.

## Modules

| Module | Owns |
|---|---|
| `session.py` | the effect shell of `ClaudeSession`: start / resume / close, `deliver()`, the observed-turn model, one event stream, interrupt, totals — it drives the transport and holds the state, and every decision it makes comes from the modules below |
| `client.py` | the transport boundary `ClaudeSession` drives: `ClaudeTransportProtocol`, `ClaudeTransportFactory`, and what the CLI says of itself when it starts: `initialized_subscription_account` and `unmounted_servers` |
| `mapping.py` | how one raw CLI stream-json frame maps to bridge events. `StreamedMessage` holds the one fact a delta lacks: `message_start` names the API message and a delta gives only a block index, so the delta's `block` is `<message.id>:<index>`, which is what the record's rows carry as `message.id` and `apiBlockIndex`; an `assistant` frame names the message and no index, so it also keeps the index of the block the next frame reports ([streaming reconciliation](../../docs/streaming-reconciliation.md)) |
| `inbound.py` | what one inbound JSON frame is (dispatch by `(type, subtype)`), what an input is sent as and which echo opens a turn (`delivery.py`), the background-task set, and the wait for the CLI's own answer to a task report |
| `fields.py` | shared scalar coercions and raw JSON message field readers |
| `usage.py` | the one Anthropic whole-prompt usage fold (`Usage.input_tokens` includes cache reads and writes) |
| `options.py` | pure `build_cli_args()` and `build_child_env()` builders for spawning `claude` over `stream-json` stdio |
| `frames.py` | pure NDJSON `encode()`, `classify()`, control-request builders, and `control_error_response()` |
| `transport.py` | `ClaudeSubprocessTransport`: direct asyncio subprocess shell using `iter_lines`, redacted `stderr_lines` tail ring buffer, control-request correlation, and process-tree teardown |
| `settle.py` | how one result settles a turn: the stream event, the new session id and the running totals |
| `context.py` | per-message usage and result `modelUsage` context-window extraction for `ContextUsage`, reading only the session model's window entry |
| `config.py` | `BridgeConfig` |

The package door (`__init__.py`) re-exports the pure half; `ClaudeSession` and the errors it
exports come from `base.lm.harness.claude.session`, so the door itself stays `strict`.

## Three responsibilities

1. **Start / resume the session.** `ClaudeSession.start()` opens the session and
   writes the CLI's own working surface: no system-prompt override, no approval
   callback, and the MCP servers the caller names. `resume` comes from the caller or from the
   registry.
2. **The handoff rides the first input.** The bridge puts the rendered handoff in
   front of the first input of a fresh session; a resumed session gets none, its
   transcript already carries it.
3. **Map events back and persist the identity pair.** `events()` is the single
   outbound stream, and the registry writes `agent_id ↔ session_id` as soon as
   the CLI reports its `system/init` frame.

## Configuration

| Field | Default | Reason |
|---|---|---|
| `model` | `claude-sonnet-5-6` | full id from the bundled CLI's model table; an alias would let an upgrade change the model |
| `fallback_model` | `None` | optional `--fallback-model <model>` (single model or comma-separated list, rejecting empty segments). Verified on CLI 2.1.358: on HTTP 529 `overloaded_error`, the CLI retries the main model, switches to the fallback for that turn, and retries the main model on the next turn. Same value as `model` is accepted per the CLI contract |
| `exclude_dynamic_system_prompt_sections` | `False` | optional `--exclude-dynamic-system-prompt-sections` flag. Verified on CLI 2.1.358 with `--append-system-prompt`, `stream-json` stdio, and bidirectional `--resume` (create/resume and cross-resume all succeed). Defaults to `False` because on 2.1.358 `cwd`, OS info, and git status already ride in `messages`, and enabling the flag only strips 354 bytes of static guidance (`# Session-specific guidance` and the `/fast` note) |
| `autocompact_tokens` | `None` | optional `--autocompact <tokens>` override; `None` omits the flag so the CLI uses its default `auto`. Rejects booleans and integers below `100_000`, matching CLI 2.1.358's validation error (`must be 'auto', or at least 100k`) |
| `tools` | `None` | retain the complete native CLI tool set; an explicit tuple restricts it |
| `allowed_tools` | empty tuple | preapprove named tools without changing the available tool set |
| `mcp_servers` | empty tuple | stdio servers added through `--mcp-config`; their `env` is on the command line, so it holds no secret. One that the CLI did not mount is [warned about](#claude-specific-invariants) |
| `permission_mode` | `bypassPermissions` | headless session with no approval layer: the CLI must not park on a prompt nobody can answer. The workspace is the boundary. |
| `cancel_settle_seconds` | 5 | reaping is normally far faster; 5s tolerates load without hiding a leak |
| `compact_boundary_seconds` | 5 | grace after the slash-command result confirms compaction for `compact_boundary` to reach the stream; the two facts can arrive in either order and a missing boundary after the grace raises `HarnessCompactError` |
| `max_buffer_size` | 64 MiB | CLI NDJSON frame bound passed to `iter_lines`; Bash results, file reads and screenshots can exceed 64 KiB `StreamReader.readline()` limits. A positive integer (booleans are rejected), configurable per bridge; the bound still prevents unbounded message accumulation. |
| `max_buffered_events` | 256 | text deltas are droppable past this; control events are bounded by tool-call count |

Native user, project and local settings remain enabled, including CLAUDE.md,
skills, hooks, plugins and configured MCP servers. The adapter does not set
`setting_sources=[]` or strict MCP isolation, which would also drop the user's own
connectors. It adds `mcp_servers` (a Host turn names the
[shared Chrome tools](../../../../../meiva_builtins/mcps/docs/chrome/chrome.md#one-shared-chrome)),
passes `--no-chrome`, and never overrides the provider system prompt. The Host
uses the native session URL denylist for its Bridge endpoints, which lets Claude
keep loading and approving the rest of the MCP configuration in its usual way.
Model/effort selections override
only those execution choices; authentication still follows the credential boundary.

## Background tasks

A `Bash` command the model starts with `run_in_background=true` outlives its turn,
and the CLI reports its end on its own:
[background tasks in a Claude session](background-tasks.md).

## Compaction and context usage

`ClaudeSession.compact()` writes the stream-json user message
`{"type":"user","message":{"role":"user","content":"/compact"},"parent_tool_use_id":null}`
over stdin as a `user` JSON frame. Leaving `client_composed` unset ensures the CLI dispatches the leading slash
command. It returns only after the slash-command `ResultMessage` confirms success and the
`system/compact_boundary` event has emitted `ContextCompacted`, in either order; after a
successful result the boundary has `compact_boundary_seconds` to arrive before compaction
fails. That result never touches the open turn, totals or turn events. `compact()` raises
`CompactWhileRunningError` immediately while a turn is open, an input is in flight
(`SENT`/`RECEIVED`) or a background-task answer is pending, and `HarnessCompactError` on a
CLI rejection, failure, missing boundary, stream end or an input turn opening while
compaction is pending. A background-origin `ResultMessage` is never taken as the compact
result.

`ContextUsage` is emitted for each assistant message that carries usage: `used_tokens` is
the whole prompt (uncached input plus cache read and cache creation, the same sum as
`Usage.input_tokens`). When a `ResultMessage` reports `model_usage`, its
`contextWindow` for the session model's own entry fills `window_tokens` and emits a
refreshed reading for the last used token count; a missing or unknown model entry leaves
the window unknown rather than guessing another model's window.
`ClaudeSession.context_usage()` returns the last emitted reading.

## Claude-specific invariants

- **Inputs carry a uuid.** Every input is sent as a user
  message with a uuid derived from its key (`delivery.key_uuid`), and the session starts the CLI with
  `--replay-user-messages`. The write is a weak receipt (`InputReceived`, WEAK). The echo of our uuid
  or the verified record of an opening input is `InputInContext`. An unlabelled or human result
  before any confirmation fails the session when
  an input is in flight. A result with its own non-human origin can arrive first on resume, for
  example when the CLI reports a stopped background task.
  Where the model gets the input depends on the CLI:
  at the next tool boundary (the echo arrives mid-turn and joins that turn) or, when the turn has no
  tool left to cross, about a second after that turn's result, as a turn of its own (the echo arrives
  with no turn open and starts one: `TurnStarted(HARNESS, QUEUED_INPUT_REVIVED, keys)`). The same
  happens to an input queued when `interrupt()` ran. Observed on CLI 2.1.301 (the SDK's pinned binary;
  the machine's `claude --version` can be older). Later observations and CLI alignment:
  - **2.1.322**: background-task answer behavior below and transcript-backed idle turn admission.
  - **2.1.330+ / 2.1.358**: `CronCreate` / `/loop` session auto-expiry extended from 7 days to
    30 days (`CRON_EXPIRY_SECONDS = 30 * 24 * 3600.0`). Optional
    `--exclude-dynamic-system-prompt-sections`, `--autocompact <tokens>`, and
    `--fallback-model <model>` flags are wired in `BridgeConfig` and `build_cli_args()`
    (verified on CLI `2.1.358` against local Fake LLM).
- **Turns open on provider evidence.** Claude 2.1.322 can write the opening user row
  before it starts the model request, then hold the replay echo until the model sends its
  first stream event. For an idle submission with an existing transcript, the session
  locates a resumed record at startup, including records in its previous project
  directory. The send only samples the file identity and fixed-size tail before writing.
  The async append scan waits for the CLI to bind the same session and checks one bounded
  window of new bytes at 50, 150, 350, 750 and 1,550 ms after the write, stopping as soon
  as the stream settles the input or the session starts another turn. The first complete
  top-level user row must belong to that session and match the submitted UUID. This admits
  the ordinary input turn once, and a later echo does not reopen it. A fresh transcript,
  a file that changed identity, an opening row outside the 256 KiB read window, or an
  input submitted during an open turn still relies on the stream.
  Live assistant blocks stream as they arrive. The result supplies native diagnostics
  and errors, and timeline replay reads from the transcript.
  A turn may also open at an echo that names an origin (`task-notification`, a timer word)
  or at the first content received with no turn open. A `ResultMessage` ends it.
  Echoes that are not ours (`[Request interrupted by user]`) are ignored.
  Each turn is reported once under its own id; there is no alias completion.
  Causes of a CLI-started turn: `BACKGROUND_TASK` (a task notification preceded it or its origin is
  `task-notification`), `SCHEDULED_WAKE` (an origin naming cron, schedule, timer, wake, loop or
  monitor; no real sample exists yet, the shape is a guess), otherwise `UNKNOWN`.
- **A tool server that is not there is named in the log.** The CLI can drop a server of
  `--mcp-config` without an error: 2.1.358 keeps the name `computer-use` for itself, and a server
  with that name is only absent from `system/init`. Each init is compared with `mcp_servers`. A
  configured server that is absent (`missing`), or listed with a status other than `connected`,
  gives one warning (`event=claude_mcp_server_unmounted`) with its name and status, and the
  session goes on. The CLI sends an init at the start of every turn, so the same status is not
  repeated. The user's own servers are not checked.
- **`total_cost_usd` is a running total.** A turn's `cost_usd` is what the total grew by since the
  result before it, and `cumulative_cost_usd` is the total itself. A resumed session goes on from
  its earlier total, so the cost of its first turn is unknown (`None`). `/clear` starts the total
  again from zero. A compaction adds to the total and to no turn. Measured on CLI 2.1.358.
- **Cancellation is asserted.** `interrupt()` reports whether the turn's foreground tool
  processes are gone ([what an interrupt stops](../../docs/harness.md#what-an-interrupt-stops): the MCP
  servers the CLI starts, even mid-turn, and background commands are not counted), and `settled=None` when the CLI pid is unobservable. A
  result attributed to the foreground confirms cancellation when its
  `terminal_reason` is `aborted_streaming` or `aborted_tools`. Older CLIs can
  omit this field, in which case the bridge uses the ordinary result verdict.
- **The child environment is closed by the process owner.** The host builds the
  closed `EXTERNAL_CLI` recipe (`base/host/env/processes.py`) and
  the session calls `closed_cli_environment` immediately before connecting and
  passes the resulting mapping straight to `create_subprocess_exec(..., env=env)`;
  nothing from the parent environment rides outside the recipe. The inherited
  model credentials are therefore absent in the session: without this rule
  a claude session's Bash tool can read the host's `OPENAI_API_KEY`. The
  Claude ambient-auth variables (`ANTHROPIC_API_KEY`,
  `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_CUSTOM_HEADERS`,
  `ANTHROPIC_WORKSPACE_ID`, `CLAUDECODE`) and `CLAUDE_CONFIG_DIR` are removed.
  Without `CLAUDE_CONFIG_DIR`, Claude reads `<runner HOME>/.claude` and the default
  macOS Keychain entry `Claude Code-credentials`, so it finds the same login and
  saved sessions as a terminal `claude`. Setting `CLAUDE_CONFIG_DIR`, even to the
  default path, makes Claude use a separate hashed Keychain entry
  (`Claude Code-credentials-<sha256[:8]>`), and an empty value can prevent it from
  finding an existing session. The host SDK socket and the runner's home ride
  because they are launch facts in the recipe — a tool the CLI spawns reaches the
  host as its own agent through that socket. The direct transport spawns `config.cli_path` straight with the closed environment
  and runs no separate version-probe subprocess.
- **The CLI's own system prompt, preserved by omitting `--system-prompt`.**
  `build_cli_args()` never passes `--system-prompt` (avoiding the `--system-prompt ""`
  stub pitfall) and passes `--append-system-prompt` only when `system_prompt_append`
  is set. Every session carries the default prompt as a prefix. After
  deployment, new sessions use the default prompt; whether a resumed session switches
  depends on the CLI's `--system-prompt-snapshot` (default `on`: the prompt "is
  rendered on the conversation's first request ... and recorded; every later request
  and resume sends the record as-is"), which has not been measured here.
- The main timeline follows the parent conversation. The adapter processes task lifecycle and
  completion reports, then discards child content marked by `parent_tool_use_id` before turn
  attribution. The parent record reader skips sidechain rows before parsing and opens only the
  main session file. Parent tool calls, results, and task notifications retain their call identifiers.
- **A killed host leaves the CLI behind.** If the host is SIGKILLed, the bundled
  CLI reparents to init and keeps the session; a supervisor must sweep it by the
  session id in the registry.

## Testing

`base/lm/harness/claude/tests/` covers pure frame handling (`test_frames.py`), CLI argv/env
(`test_options.py`), raw JSON inbound/mapping/settlement (`test_inbound.py`, `test_settle.py`),
real stdio subprocess behavior (`test_transport.py`), and `ClaudeSession` against
`fake_transport.py` (`test_session.py`, `test_session_reliability.py`): turns, tool calls,
interrupts, rate-limit events, unmounted tool servers and cost, with no CLI and no quota.
