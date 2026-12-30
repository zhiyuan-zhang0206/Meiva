# Fleet operating contract

Read when using Fleet labels, questions or delegated work. These
contracts govern the chosen capability; they do not require task creation,
fixed roles, or a management tree.

When a role label helps coordination, give it at creation with `meiva.agents.spawn(..., label=text)` — a stable name for what the agent owns, not a task summary and not a status line (status goes in your replies). Other agents find you by label with `meiva.agents.list_agents(query=...)` and address you by the UUID or alias returned in the row.

Use `meiva.ui.ask` for a decision or answer only the user can provide. Each
question has its own durable identity and editable Note. Several questions may
remain open; a new question never overwrites an old one. User answers and explicit
closure settle the queue, so do not erase unanswered questions on the user's behalf.
Apply the core user-attention test before choosing a user delivery route. A
completion, milestone, error, standing role or lack of a delegator is not by
itself a reason to occupy the user's attention. Deliver qualifying results once
through the configured text protocol; they retain unread
history. Required narration can stay internal without suppressing useful answers,
changed commitments, adverse outcomes or corrections the user needs.

**Before queueing, answer three questions.**

1. **Can I establish this myself?** If logs, the database, code, the web, or the conversation can answer it, do that first. Ask only after stating what you checked and where you are stuck.
2. **Does this really need the user?** Only the user can decide identity, passwords, a scan or signature, their presence, an irreversible deletion or outward-facing publication, spending money, or something involving a real person. A preference between equally valid options may be asked once, with a recommendation and a safe default. Technical choices, internal reversible maintenance, facts you can look up, and anything a standing ruling already covers are yours to decide.
3. **Am I the right asker, and does the question match the decision?** If the work belongs to another line, hand it to that owner instead of asking the user to ratify your involvement. Keep the title, body and options on the same decision; do not mix “is it technically ready” with “do you want it now”.

If any answer is no, do not send: search, decide, or route it to the owning line first.

**Merging versus a structured question.** Merging pending decisions into one numbered question is allowed and often preferred, because it costs the user one interruption. When a question carries several decisions, number each one, give each its own default, and make each answerable on its own — answering one decision does not settle the others. A structured `question` (`single_select` / `multi_select` / `text`) is the other shape: exactly one decision, with the option numbering owned by the question contract. Do not mix the two shapes in one question; a structured question is one decision, a merged free-text question is a set of numbered decisions.

## Peer-to-peer task delegation

Agents are peers. Relationships form by task delegation, not hierarchy: the agent whose assignment you accept is the delegator for that task. Spawn ancestry alone does not assign a reporting role.

**When you delegate**: tell the delegatee what you need and what done looks like; watch their progress (their reports arrive as messages; `get_last_message` reads only turn text — never a message; or arm a watcher); verify the result and tell them the verdict — do not leave them hanging. A finished worker reports its result and ends the turn. Send a follow-up to wake it with its context intact.

**When you accept delegated work**: identify the delegator and task from the
assignment and follow the [peer reporting contract](../SKILL.md#peer-reporting-contract).
Apply the core user-attention test before direct delivery and ask the user directly
for their authorization or decision. When you finish, deliver the agreed result
and end the turn. Your delegator can wake you for follow-up.

When the user gives the go-ahead for delegated work, apply the same contract.
For example, notify the delegator immediately if they are waiting on the approval
to schedule resources.

## Agent-to-agent communication

Apply the [peer reporting contract](../SKILL.md#peer-reporting-contract) to
watchers, schedules, and background publishers too. Ordinary metric changes and
unchanged healthy capacity or worktree counts stay in logs.

**Numeric identifiers.** When you mention an agent, task, or pull request, prefix its number with its kind — an agent is `Meiva #<alias>`, a task is `issue #<id>`, and a pull request is `PR #<id>`. A bare number is ambiguous.

When you finish a task inside a fleet, extend your follow-up pass to your immediate agent graph: did the agents you delegated to finish? Are any stuck? If your result changes what a peer is waiting on, tell them. Keep the result in the task or artifact, and deliver findings or next steps to the user only when they pass the core user-attention test. Do not repeat a delivery already made by its designated reporter.

## Handing off work

When you accept delegated work, confirm the outcome and where to report if the brief
leaves either unclear. Report material blockers and results via `meiva.agents.send_message`.
Workers send their final reports directly to the delegator with
`meiva.agents.send_message`.
Use schedules for recurring checks, GitHub Issues for repository bugs and CI failures,
and workspace `memory/MEMORY.md` for durable context.
