# External Bridge

The Bridge connects this machine's native Claude Code, Codex and Antigravity
sessions to its Meiva Host. One process serves all of them. Every 3 seconds it
reads the list of claimed sessions from `GET /bridge/v1/bindings`; a session
that appears gets its own task, and the task ends when the binding is revoked.
A failing session retries after 15 seconds without disturbing the others. A Host
that is restarting or answers with a server error (5xx) is waited out: the
session goes on, and what the Host did not take is sent again.

A session joins by calling `claim_identity` on the Host's
[local MCP surface](../browser_http/external_mcp/README.md#local-bridged-mcp).
Nothing in the Bridge is configured per session.

## Installing

```sh
meiva bridge install
```

Run it once per machine, from a terminal in the logged-in macOS session. It
writes and starts the LaunchAgent `meiva.bridge.local`, which runs
`meiva-external-bridge` with three arguments:

- `--bridge-url`: the Host's `/bridge/v1` endpoint on loopback.
- `--token-file`: `<host_home>/local-mcp.token`, the machine token the Host
  writes on its first start. The Bridge reads it on every request.
- `--state-dir`: `<meiva_home>/bridge/state`, the private directory for the
  [ChatGPT app's](#the-chatgpt-app) sockets. The Bridge stores nothing else.

`meiva update` stages a Bridge environment for each release and retargets the
LaunchAgent to it. `CLAUDE_CONFIG_DIR`, `CODEX_HOME` and `PATH` are kept from the
environment of the installing shell.

`meiva bridge chatgpt once|always|never` lets the Bridge reach the
[Codex sessions of the ChatGPT app](#the-chatgpt-app).

## Delivery and projection

The Host owns the Inbox and human-facing publications. The Bridge owns local
app discovery, message injection, transcript reads and provider status. It
pushes status and native transcript items using stable turn and item IDs, and
the Host serves chat and pagination from those committed projections without
accessing the provider's files or RPC endpoint.

Token usage is the exception. The Host reads the model calls of the session and its
sub-agents from the CLI's own record, with the reader that it uses for the turns it
runs itself ([External CLIs](../../meiva_harness/lm/usage/README.md#external-clis)).
It does so after each batch of events, which names the CLI's home as `record_home`:
the Bridge, not the Host, knows the installing shell's `CLAUDE_CONFIG_DIR` and
`CODEX_HOME`. While only sub-agents work, the Bridge has nothing to send, so their
calls are booked with the next event of the session.

The Bridge keeps no database. The CLI's own record is the durable copy of what
happened in a session, and the Host Inbox is the durable copy of what still has
to reach it.

The Bridge sweeps pending Inbox items from the beginning on startup, SSE
reconnect and periodic reconciliation. Each item is submitted under its Inbox
`operation_id`, so the native record shows whether it arrived, and ACKed with an
admission receipt. A projected `user_message` that carries the key also consumes
the item on the Host. A lost app response leaves the item pending until the CLI
shows the key. The full transcript can later show that the input entered
model context, a separate ARP fact.

Where each reader stands in a record, and the events the Host has not accepted
yet, live in memory. Events stay queued until the Host accepts them, so a Host
restart loses nothing. A restarted Bridge reads the record again and resends it;
the Host applies a repeated event without changing anything.

A Bridge that dies between submitting an input and the CLI recording it can
submit that input a second time. This applies to a headless Claude resume,
Antigravity, and a Codex steer that is queued or missing from the thread
history.

## Antigravity

The Bridge discovers the running app that owns the Cascade and waits for it to
open. It reads the Cascade's full record under `~/.gemini/antigravity/brain`
(desktop app) or `~/.gemini/antigravity-cli/brain` (CLI). For liveness it
uses Connect summary metadata and native steps for commands, timers and
descendants, using the same observation as the ACP adapter. An unreadable
task list can leave the work unverified. Foreground `working`, transitive
`active`, `idle`, and `unavailable` follow the
[canonical liveness vocabulary](../../docs/conventions/architecture/vocabulary.md#agent-liveness-and-descendant-vocabulary).

The record names no sender of an input. The message id comes from the app's
steps (`userInput.clientMessageId`), matched to the record row by step index.
An input row written after the last steps read waits for the next one, with the
rows that follow it. The first read of a Bridge process covers the whole
conversation, because the record is read again from its start; later reads cover
the last 100 steps, or more after a wider gap. A Bridge that has not read the
steps sends nothing.

## Codex

Codex sessions live in App Server processes, and one thread has one writer: a
second App Server is refused while the first has the thread loaded. The Bridge
therefore never starts an App Server. It joins the ones that run:

- the ChatGPT app's own, on a socket in `<state-dir>/chatgpt/`;
- the daemon that Codex CLI sessions share, on
  `$CODEX_HOME/app-server-control/app-server-control.sock` (defaulting to
  `~/.codex`). CLI sessions started with `--no-daemon` are out of reach.

It verifies the connected socket's kernel UID and PID before upgrading it to
WebSocket. For a thread that is open on one of them it subscribes there with
`thread/resume`, using only the thread ID and `excludeTurns`.

A closed thread (`notLoaded`) stays closed while its Inbox is empty: the Bridge
reads its history, reports it idle, and subscribes when someone opens it. A
pending message makes the Bridge send the same `thread/resume`, which loads the
thread with its saved model and permissions. It does so only on the App Server of
the client that the thread was created in: the daemon for a thread whose `source`
is `cli`, the ChatGPT app for any other. Loaded elsewhere, the thread would be
locked for its own client. While that client is not running, the Agent is
`unavailable` and the message stays pending.

The Bridge never answers approval requests. A turn that needs one waits until
the thread is opened in the app. An unverified socket or a rejected subscription
leaves the Inbox pending.

The Host decides which pending rows are due: all of them while the Agent is
idle, else those up to the newest `steer` row. The Bridge submits what the Host
offers in order, into the exact running turn ID or as a new turn. While the
thread runs without a known turn ID, the first row and all after it wait.
When Codex definitely refuses a steer, that row stays first and no later row
passes it. The Bridge sends it again once the refusing turn has ended or been
replaced, into the new turn or as a new one.
The Bridge looks for an input's key in the thread history before submitting it,
and an uncertain submission is acknowledged only once the history echoes that
exact key. A successful RPC receipt (`InputReceived`) and observed
model context (`InputInContext` on `item/completed` for `userMessage`, never on
`item/started`) are separate facts, so submitted messages stay `PENDING` until
Codex admits them into model context. Native user messages retain native origin,
including when a Bridge input enters the same turn. Provider turns without
opening evidence have unknown origin.

Codex versions that let `turn/start` steer an already-active turn have no
atomic idle precondition on this RPC. The Bridge checks live status immediately
before submitting and uses the exact turn precondition for steers.

The Bridge projects model and reasoning effort from `thread/read`,
`thread/resume`, `thread/settings/updated`, `model/rerouted`, and rollout
`thread_settings_applied` metadata, emitting `BridgeStatus` updates whenever
`(model, reasoning_effort)` changes. The rollout at `thread.path` is read only while
the App Server has not named a model.

Timeline projections cover `userMessage` (including inline `data:` images and
`localImage` files packed under the SSE inline budget), `agentMessage`,
`reasoning` (live streaming summary/text deltas finalized on completion),
`commandExecution`, `fileChange`, `mcpToolCall`, `dynamicToolCall`,
`collabAgentToolCall`, `webSearch`, `imageView`, `sleep`, and
`contextCompaction`, populating authoritative `started_at` / `ended_at`
timestamps from Codex's millisecond item/envelope timestamps (`durationMs` or
observed live frame time only as fallbacks; no fabricated timestamps on history
rows lacking them). Liveness reports both surviving `commandExecution`
background commands and active `spawnAgent` child threads (via child-thread
lifecycle notifications and `subAgentActivity` completion/interruption) in
`BridgeStatus.background_items`.
The Host stores the reported items with the status in `host_bridge_status`, so
they survive its restarts. A Claude or Antigravity sweep that finds new record
items on a session that is not running repeats the status, which closes a turn
that began and ended between two sweeps.

A first connection reads the newest turn. After a restart the Bridge pages the
history back to the turn that the Inbox pull reports as `read_from_turn_id`, and
resends from there under the same turn and item IDs. That is the first turn of this
session that the Host recorded. What the Host shows already does not change.

### The ChatGPT app

The app talks to its App Server over a private pipe. `CODEX_CLI_PATH` names the
executable it starts in place of its bundled Codex; `meiva bridge chatgpt`
points it at `<meiva_home>/bridge/bin/codex`, a script that runs
[`chatgpt_codex.py`](chatgpt_codex.py) from the host's `current` release. For the
app's one long-running `app-server` call, that program becomes the bundled App
Server listening on `<state-dir>/chatgpt/<pid>.sock`, and leaves a child that
carries messages between the app's pipe and the socket. The App Server ends with
the app. Every other call, including the app's one-shot `app-server` calls at
startup, runs the bundled Codex unchanged; an app update that adds another such
call has to be added to `serves_the_app`. When the current release has no such
program, for example after a rollback, the script runs the bundled Codex directly.

- `once` opens the app with the variable set for that launch.
- `always` installs the LaunchAgent `meiva.chatgpt`, which sets the variable for
  every app opened in the login session (`launchctl setenv`).
- `never` removes that LaunchAgent and the variable.

Another app that reads `CODEX_CLI_PATH` runs the same bundled Codex.

## Claude Code

The Bridge projects the session from its JSONL transcript, found under
`$CLAUDE_CONFIG_DIR/projects/` (defaulting to `~/.claude/projects/`), and
inspects `$CLAUDE_CONFIG_DIR/sessions/*.json` (never reading `.key` files) to
detect live owning PIDs, for example Claude Desktop or an interactive terminal.

While a live owner holds the session, the Bridge projects timeline updates,
model/effort, and liveness continuously, and delivers through the owner's
[inbox socket](https://code.claude.com/docs/en/cross-session-messaging#the-sessions-inbox-socket)
(`messagingSocketPath` in the same file), which Claude Code provides for messages
from other processes of the user. Claude Code takes the message into the running
turn, or starts one when the session is idle.

- The message says it comes from `Meiva`. Claude Code tells the model that the
  user did not type it and never takes it as the user's approval of an action.
- The socket confirms nothing. The message carries the deterministic UUIDv5
  (`key_uuid(native_key)`) as its `msg_id`, and the transcript row that records
  the message (`origin.msg_id`) is the admission evidence.
- Each owning process gets a message once. If it ends without that row, the next
  owner, or the resume below, gets the message again under the same ID.
- A suspended process accepts a message and reads nothing. The Bridge gives up after 5
  seconds and tries again on the next sweep.
- The socket carries text only, so attachments, images included, are staged as
  files and named in the message.
- A session that holds or refuses messages from other sessions
  (`crossSessionInbound`, or permission prompts bypassed) never writes the row.
  The item stays pending, and the session can still read and acknowledge it with
  `get_inbox` and `ack_inbox`.
- The documentation names the socket but not the line format. It is defined, as
  observed from the CLI's own messages, in `base/lm/harness/claude/peer.py`.

When no live PID owns the session, the Bridge delivers pending Inbox items
(with inline images and staged attachment notices) by running
`claude --print --output-format stream-json --input-format stream-json --verbose --replay-user-messages --resume=<session-id>`
in the session's working directory. Admission is confirmed from the echoed
deterministic UUIDv5 (`key_uuid(native_key)`), while `InputInContext` waits
until an `assistant`, `stop_hook_summary`, error, or interrupt row releases the
held `user_message` draft. An item whose UUID the JSONL transcript already
holds is not sent again. While no `claude` executable is found, the item stays
pending.

Timeline projections reuse `base/lm/harness/claude/transcript/parse.py` and
`Projector`, covering `user_message` (including inline base64 images packed
under the SSE inline budget), `assistant_message`, `reasoning` (with
`thinkingDurationMs` span), `tool_call` and `tool_call_output` (using
`call-started` timestamps when recorded), and `system_note`
(`compact_summary`, `background_task`, `scheduled_wake`). Model and reasoning
effort come from `assistant.message.model` / `requestedModel` and
`perTurnEffort` / `effort`. A level outside `EFFORT_VOCAB` is reported as none.

Liveness follows the
[canonical vocabulary](../../docs/conventions/architecture/vocabulary.md#agent-liveness-and-descendant-vocabulary),
and only while a live owner or resumed turn process holds the session:

- `working` means that the main loop is generating or running a tool: the last
  turn in the record is open and the owner reports `busy`. The owner alone is not
  enough, because it stays `busy` while sub-agents run.
- A background command (`backgroundTaskId`) runs while a process under the
  session process holds its `tasks/<id>.output` file. The record decides nothing
  here: it has no completion notice for some commands.
- A sub-agent, started in the foreground or the background, lives inside the session process.
  `subagents/agent-*.meta.json` names each one and its parent, and each one's own record is read
  incrementally like the session's, so its commands, monitors and timers are listed under it
  ([how a sub-agent ends](../../base/lm/harness/docs/background-work.md#how-a-claude-code-sub-agent-ends)).
- A monitor (`Monitor`, whose result carries `taskId` and `timeoutMs`) counts as a background
  command until its terminal notice, a `TaskStop`, its timeout (none when `persistent`), or the
  end of the process that started it.
- Session timers (`CronCreate`, `CronList`, `CronDelete`, `ScheduleWakeup`) are reported as
  schedules, with the bookkeeping that Meiva's own Claude sessions use. A one-shot timer ends when
  it fires or comes due, and a recurring job when it expires. A new wakeup replaces the pending
  one. `--resume` restores session crons, so they outlast a process restart; a wakeup does not
  count once its process ended
  ([Claude Code limitations](https://code.claude.com/docs/en/scheduled-tasks#limitations)).
