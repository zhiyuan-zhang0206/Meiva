# Message Format

## What it is

Message formats exchanged between agent, LLM, users, and other agents. `meiva_harness/agent/messages/` defines construction of various messages; `meiva_harness/input_composer/chat_inbound.py` assembles `kind='chat'` inbound rows into HumanMessage (including inline multimodal images).

## Message Types

### System note envelope

The Meiva Multi-Harness Runtime (MMHR) delivers two kinds of message to Meiva Harness (MH),
Claude Code, Codex, Antigravity, and standalone MCP clients. A harness receives
both in the user role. MCP exposes the same text in `get_inbox.messages[].content`.

| MMHR message | Source and model-facing text |
|-------------|------------------------------|
| Human message | Free chat from the human (`user`), with an optional timestamp on its own line |
| System note | Structured human replies (`reply`), peer agents (`agent:<alias-or-uuid>` and external callers), schedule fires, lifecycle updates, and MMHR platform context blocks |
| Background task notification | Watcher notices (`watcher:N`) and background shell completions (`shell:N`) |

An MMHR system note opens with `<system_note>` and closes with `</system_note>` on
separate lines. The first line inside the tags identifies the
message and sender, followed by the timestamp when enabled. Peer sender details
use the available UUID, alias, and label. An external caller without an enrolled
identity is attributed as an unidentified agent.

### Harness-internal XML envelopes

Non-human envelopes that are NOT MMHR `<system_note>` platform messages use
semantic XML tags owned by `base/lm/prompt_tags.py`:

| Envelope | Purpose |
|----------|---------|
| `<attachment>` | MH inline `meiva.self.attach` notice block |
| `<background-task-notification>` | Background shell (`shell:N`) and watcher (`watcher:N`) notices |
| `<context-summary>` | MH replacement compaction summary (produced by automatic compaction, `meiva.self.compact`, or a `compact_request` from the claim queue) |
| `<harness-reminder>` | MH-internal reminders (`compact_reminder`, `reply_visibility`) |
| `<harness-notice>` | MH-internal notices and compaction instructions (`compact_failed`, `history_dump`, `thinking_dropped`, `new_skills`, `exec_timeout`, `sdk_expand`, `memory`, `agent_memory`, `inherited_memory`, `skill_recall`, `preloaded_skills`, `agent_id`, `timezone`, project context) |

`<system_note>` stays reserved strictly for MMHR cross-agent and platform
events. [Cluster vocabulary](../../../../docs/conventions/architecture/vocabulary.md)
defines these layers.

`base/lm/system_note.py` owns `<system_note>` framing through `wrap_system_note`
and the paired `SYSTEM_NOTE_LEAD` and `SYSTEM_NOTE_TRAIL` constants.
`base/lm/prompt_tags.py` owns the semantic XML envelopes above via `XmlTag` and
`HARNESS_XML_TAGS`. An inbox note keeps the original body, including the
`Re: question #<id>` blocks of a question reply.

### Inbound Messages (`inbound_message`)

- `meiva_source` records the source and `meiva_inbound_id` ties it to the inbox
  row. The Meiva Harness timeline credits question replies to the human.
- `meiva_inbound_body_start` is the length of the complete model-facing head.
  Readers use `inbound_body` to slice the original leading text block by offset
  and remove the closing line when present. The live web timeline uses the
  authoritative inbox body and source. Both paths hide the model-facing human
  timestamp prefix while retaining the message time as metadata. Existing
  history keeps its stored format. A missing or invalid offset is an old stored
  shape and fails the read; the final migration rewrites it.
- `content` plain text or multimodal block list
- `image_urls` keeps timeline reference URLs; model `content` may embed base64.
- Two times in metadata: `meiva_created_at` keeps its meaning (an inbound's is its ARRIVAL time, the source row's `created_at`; other messages' is when they were produced). `meiva_picked_up_at` is when an injected message (inbound, note, attachment) was put into the LLM context, i.e. when the model reads it; the builders stamp the instant the caller hands in (`attach_message`: its `created_at`; `inbound_message`: `times=InboundTimes(arrived_at, picked_up_at)`). AIMessage and tool output carry no `meiva_picked_up_at`: their `meiva_created_at` already is the read time. Time-ordered readers (timeline, history tree, history dump) use `message_read_time()` (`meiva_picked_up_at`, else `meiva_created_at`); delivery tracking uses `inbound_messages.created_at`. The body envelope header (`wrap_inbound`) keeps the arrival time so the agent knows when a message came in.

### Timestamp ownership

`TimestampPolicy` carries the configured `message_timestamps` switch, cluster timezone,
and captured instant; every rendered stamp always includes the abbreviated weekday. All inbox sources use the policy supplied by
their adapter. MH uses its configured policy. Hosted external harnesses retain
their default without a timestamp prefix, as do standalone MCP clients. Chat stamps its original creation time; the recorded
body offset includes the complete emitted head in either switch state.
`system_note_message` owns its prefix, using `created_at` or otherwise `picked_up_at`.
Callers pass unprefixed content and the policy rather than adding a second timestamp.
MMHR lifecycle, heartbeat, context and reply-visibility notes use this writer.

Compaction uses the same policy. Replacement summaries keep their classifier heading
first, then the configured timestamp immediately before the summary body. The
`message_timestamps` switch remains available; the weekday is always shown. Historical checkpoints are not rewritten.
The Timeline body contract stays independent of model-facing formatting.

Provider-owned subagents and internal runtime events receive no Meiva prefix.
The execute_code attachment package remains an internal multimodal companion to
its already stamped ToolMessage; its caption/image pairing is unchanged.

### NoteTag Enum
- Marks the source and nature of the message
- Used by agent to distinguish user messages vs agent messages vs system notifications
- canonical definition + `meiva_msg_type` discriminator (`MeivaMsgType`) + typed reading `read_meiva_kwargs()` all in `meiva_harness/messages/kwargs.py` (see [Agent Messages](messages.md))

### System Messages (`system_note_message`) & Harness Notes (`harness_note_message`)
- `system_note_message` builds MMHR platform notification messages (heartbeats, process-lifecycle transitions, and MMHR-originated system notes), wrapped in `<system_note>`.
- `harness_note_message` builds MH-internal notices and reminders, wrapped in `<harness-notice>` or `<harness-reminder>` without the `from MMHR` attribution while preserving `meiva_msg_type="system_note"` and `meiva_note_tag` for timeline compatibility.

### Exec Output (`exec_output_message`)
- Wraps sandbox execution results from `execute_code`
- Contains merged stdout/stderr output
- `created_at` is a required argument: every writer (exec node, repair hook) stamps `meiva_created_at`, which is also the read time

### Attachments (`attach_message`)
- The media message of the files one exec call registered with `meiva.self.attach`; see [Attachment Message](attachment-message.md)

### Chat Inbound Assembly (`meiva_harness/input_composer/chat_inbound.py`)
- Assembles `kind='chat'` inbound rows into a `HumanMessage`: plain text via envelope wrapper as string message; multimodal inbound places text as first block, then uploads referenced images as provider base64 blocks inline to the model.

## Key Dependencies

- [Agent Graph (LangGraph Execution Graph)](../../graph/docs/graph.md) — message passing between LangGraph nodes
- [System Prompt — System Prompt](../../graph/docs/system-prompt/system-prompt.md) — system prompt + message history = LLM input
- [Context Window — Context Management](../../graph/docs/context-window/context-window.md) — message history is the main consumer of the context window

## Entry Points
- `meiva_harness/agent/messages/__init__.py:inbound_message(*, content, source, inbound_id, body_start, times, image_urls=)` — envelope-wrapped inbound message
- `meiva_harness/agent/messages/__init__.py:system_note_message(...)` — system notification (with `NoteTag`)
- `meiva_harness/agent/messages/__init__.py:exec_output_message(...)` — execution output; one shape for every ending. The structured record is `meiva_exec_status` (`ExecStatus`: completed / failed / timed_out / cancelled / halted / not_run / unknown), `meiva_exec_started_at` (the end is `meiva_created_at`), `meiva_exec_ms` and `meiva_exec_body_start` (where the body begins after the header); readers use these fields and never parse the header text, which is for the model. Results written before these fields existed carry no offset; the hierarchy catalog shows them whole, header included, instead of parsing the header
- `meiva_harness/agent/messages/__init__.py:attach_message(...)` — the media message of the files attached by one exec call ([Attachment Message](attachment-message.md))
- `meiva_harness/input_composer/chat_inbound.py` — chat inbound → HumanMessage assembly (multimodal inline)
