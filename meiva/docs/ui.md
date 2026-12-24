# meiva.ui — User Interface

## What it is

`meiva.ui` lets agents show the user a message during a turn, ask questions and show steps. Each
operation resolves the caller through the SDK context entry before sending a
write. In a bridge-launched external shell, the first UI call attaches the
shell's registered identity just as an agents or tasks call does; a failed
admission remains an error.

## Messages

A reply belongs in the last message of a turn. `display_to_user(content)` is for what the user
should read while the turn goes on: Claude rewrites longer text between tool calls into a
summary, so only a tool call carries the exact words. The message is one row of the conversation,
as a reply is, and a repeated `operation_key` adds none. The Meiva MCP server's `display_to_user`
tool for a personal or external agent is the same operation; see
[External MCP](../../.agents/skills/meiva-guide/external-agents/references/external-mcp.md) and
[the decision](../../docs/decisions/engineering/notifications/2026-12-24-a-tool-carries-replies-during-a-turn.md).

## Questions

- `ask(questions) -> list[int]` appends one question per item (`title`, optional `content`,
  `type` text / single_select / multi_select, `options`, optional `note_suggestion`) and
  returns each question's global ID in the order given. Text questions have one answer field;
  choices keep an optional Note. `note_suggestion` offers light candidate text for that field
  until the user explicitly applies it. The user answers all open questions together, each
  answered or skipped.
- `close_question(question_id) -> None` closes one of the agent's own unanswered
  questions (`resolution='withdrawn'`): its notification is withdrawn, the user no
  longer sees it as awaiting an answer, and nothing is delivered to the agent. A
  closed question closes again quietly; a missing or foreign id raises
  `LookupError`; one the user already answered or dismissed raises `ValueError`.
  A question cannot be edited.

Any number of questions may be open at once, from one call or several. The user's reply
arrives in one MMH system note with a `Re: question #<id>` block per question. There is no
read entry for questions: the runtime shows the agent its unanswered questions itself.

The runtime owns operation identity for SDK writes and deterministic replay.
New Ask records do not expire automatically. Their content and answers remain durable.

Asking during work never ends the turn. Ask carries awaiting-answer state.
Reading is not answering, and closing without an answer grants no
authorization. Each ask sends a system notification, withdrawn when the
question is answered or closed. Rewriting `to_user.md` cannot overwrite pending
questions; it remains an editable overview.

## Steps

`set_steps(steps, goal)` replaces the pinned steps checklist and returns its updated
snapshot. A non-empty list requires a concise, non-empty `goal` sentence stating what
the steps accomplish; the UI shows the goal as the panel header. Pass an empty list
with no goal to clear it. Each item has a concise `title` and a `status` of
`pending` (not started), `in_progress`, `paused`, `done`, or `skipped`. A step that has
started and waits for a person or an external result is `paused`, not `in_progress`; its
title says what it waits for.

## Delivery modes

`naive` shows ordinary assistant text; `prefix` (the compatibility default)
requires an explicit visibility marker. Ask is available in both modes. Mode is
frozen per agent and follows the ordinary config/restart lifecycle.

## Key Dependencies

- [Frontend UI](../../ui/web/src/docs/frontend.md) — Timeline, publications and questions.
- [Numbered questions](../../meiva_builtins/features/fleet/docs/questions.md) — question answers.
