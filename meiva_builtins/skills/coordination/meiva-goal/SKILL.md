---
name: meiva-goal
description: "Sustains a finite Meiva goal across turns. Use when pursuing a verifiable outcome that requires continued execution or supervision."
---

# Goal Mode

Pursue a terminal outcome across turns. A finished turn, a plausible artifact,
or a peer's completion report does not establish that the goal is met. Keep
working while continuation is authorized, until acceptance evidence supports
completion or you deliberately pause with a handoff.

**User instructions override this ceremony.** When the user has already given
concrete instructions and authorization, execute them directly. Do not force a
Define-Goal step or stop to ask for confirmation of what was already specified.
Stop and ask only at a real permission, budget, or irreversible-action boundary
the user's authorization does not cover.

Reading this skill does not assign you a watcher or worker role. Choose the
arrangement that serves the goal: execute directly, delegate to peers, review
another peer's work, or combine implementation and supervision. Change that
arrangement when useful. Watcher and worker describe responsibilities in one
arrangement; they are ordinary peers, not special agent types.

The watcher/worker loop below is **one available way** to sustain progress. Use
it when supervising another peer is useful; do not spawn a worker or launch an
idle watcher merely because you read this skill. If you execute directly,
apply the same acceptance and continuity disciplines to your own work. A peer
can independently review your results without owning all implementation.

This is a working method, not a special function or framework. The optional
supervision example composes existing messaging and background-wait capabilities.

## Completion and continuity

- **Preserve full scope.** Pursue the requested end state rather than
  substituting a narrower, safer, or easier-to-test subset to finish a turn.
  Keep constraints, non-regression checks, and stop boundaries intact across
  rounds; never trim the tail of a goal contract when persisting or forwarding it.
- **Audit against authoritative state before claiming completion.** Keep a
  definition-of-done checklist derived from the goal. Treat completion as
  unproven until re-checked against the saved goal record (not memory) and
  current files, command output, or UI state. Reports guide what to inspect;
  they are not acceptance evidence. Treat missing, indirect, or unverified
  checks as not met, name remaining defects with a concrete reproduction or
  other actionable evidence, and claim completion only when every required item
  and non-regression constraint verifiably passes. When executing directly on
  high-consequence or qualitative work without deterministic checks, consider
  having a fresh-context peer verify the artifacts given only the goal checklist
  and artifact paths — omitting your working rationale so confirmation bias does
  not carry over.
- **Distinguish stop boundaries from technical obstacles.** Stop and ask
  immediately when hitting an explicit permission, budget, or irreversible-action
  boundary. For technical or diagnostic obstacles within scope, do not report
  `blocked` on the first failed attempt while viable in-scope paths remain; try
  distinct approaches and declare `blocked` only at a genuine impasse, recording
  the paths attempted, observed evidence, the specific blocker, and what external
  input or state change would unlock progress.
- **Require real progress per round and converge cleanly.** Each round must
  change authoritative state, confirm a live external wait (polling an active
  process, job, or watcher handle rather than trusting stale logs or lock files;
  an observation timeout calls for checking current target status, not blind
  restart), or yield diagnostic evidence that changes the next experiment. Do
  not repeat equivalent actions that produce no new evidence, and stop
  re-polishing once an audit finds zero substantive defects against the checklist.
- **Maintain durable progress and pause cleanly.** Keep progress and evidence in
  durable notes. Re-read the goal, latest progress, and handoff after context
  loss or restart; preserve completed work and peer IDs. A budget reminder calls
  for reassessment. If you pause, save artifacts and
  record the incomplete goal, verified checks, remaining work, relevant peer and
  watcher session IDs, and the condition for resuming. Tell collaborating peers
  where to read the handoff. Do not continue or re-arm supervision while
  deliberately paused; late notices do not authorize resuming.

Use this method for work that can finish. Idle is a review point, not proof of
failure or permission to keep pushing. Respect deliberate pauses. Perpetual,
trigger-driven roles (such as inbox polling or daily checks) belong in
`meiva-guide.schedules`; temporary waits use bounded `meiva.shell.run_background`.
Review recurring work against that round's outcome.

## Optional pattern: supervise a peer

In this example, you take the supervising role and another peer executes the
work. Reverse, share, or combine those responsibilities as needed. The steps
below apply only when you choose this pattern.

1. **Choose a target peer for the goal.** Use an existing peer when appropriate.
   If delegation is useful and no suitable target exists, spawn a peer:

   ```python

   target_id = str(meiva.agents.spawn(
       prompt="<the goal, stated as a concrete task>",
       label="<the peer's role>",
       config_overlay={"harness": "meiva", "llm_model": "deepseek-flash", "reasoning_effort": "max"},
   ).uuid)
   ```


2. **Launch the watcher as soon as the target ID is known.** Read the reference
   watcher from this skill's directory, substitute the target ID, and launch it.
   Its initial status check also covers a worker that has already gone idle.

   ```python
   import shlex
   import sys
   from pathlib import Path

   watcher = meiva.files.read(f"{meiva.skills.meiva_goal.path}/scripts/watch_idle.py")
   watcher = watcher.replace('TARGET_AGENT_ID = ""', f'TARGET_AGENT_ID = "{target_id}"')
   watcher_path = Path(f"goal-idle-{target_id}.py").resolve()
   meiva.files.write(str(watcher_path), watcher)
   watcher_session_id, _ = meiva.shell.run_background(
       shlex.join([sys.executable, str(watcher_path)]), timeout=21600, name="goal-idle"
   )
   ```

   Record the returned handle's `session_id` (and `output_path` for its log) with your run notes.

   The watcher subscribes to the target's lifecycle updates and, the moment the
   target goes idle, sends you a reminder. Then it exits (one-shot). `ttl` is
   a safety bound: if the target somehow never idles within it, the watcher stops
   and pings you anyway, so you are never left waiting forever — re-arm if needed.

3. **Wait or pursue other useful work.** The watcher's reminder will wake you
   when the target idles. If there is nothing else to do, return idle; supervising
   a peer does not prevent you from contributing implementation or other checks.

4. **On the reminder, check authority and the latest handoff before evaluating.**
   Use a budget reminder to reassess progress. If you
   or the worker decide to pause, preserve results and write that decision before
   returning idle. Record the goal as incomplete, with the reason, artifact paths,
   verified checks, remaining work, peer IDs, watcher session IDs and the condition
   for resuming (for example a revised budget or a smaller authorized scope).
   Tell the other peer where to read the handoff. Do not automatically re-arm or
   send defect nudges while paused. Late idle/checkpoint/exit notices and a restart
   do not satisfy the recorded resume condition. Read the handoff first after
   recovery; preserve the same IDs and completed work when resuming.

   **While continuing, judge with checklist + evidence, not impression.**
   Keep a definition-of-done checklist (derived from the goal) in your own notes.
   For each item, verify the ARTIFACT yourself: re-run its checks, read the code,
   drive the UI where you can. Every defect you name must carry evidence —
   file path, line number, and a repro command — so the rejection is actionable,
   not a vibe. The target's report is a map of what to check, never evidence
   itself. **Judge conservatively — default to not-done.** Call it *met* only
   when every checklist item verifiably passes.

   - **Goal met** -> tell the target it is done, citing what you verified:
     ```python
     meiva.agents.send_message(
         target_id,
         "Goal complete: <what was verified, one line each>. "
         "Deliver the result and record completion.",
     )
     ```
     Completion ends this goal loop. The peer decides its next lifecycle step
     under the applicable instructions; meeting a goal does not require killing
     a persistent peer or preventing it from serving other work.
   - **Not yet** -> send a numbered defect list, each tagged with a category
     and its evidence, then re-arm a fresh watcher (the previous one already
     exited) to wait for the next idle:
     ```python
     meiva.agents.send_message(
         target_id,
         "Not done. Defects:\n"
         "1. [omitted] <requirement not implemented at all> — <path:line where it "
         "should be; what you observed instead>.\n"
         "2. [misunderstood] <requirement implemented wrong> — <path:line, what the code "
         "does vs what the goal says>.\n"
         "3. [slacked] <check skipped or shallow> — <e.g. test.js has no case for X; "
         "repro: node test.js | grep X>.\n"
         "Fix all of the above; anything marked omitted needs a real implementation, "
         "not a comment.",
     )
     watcher = meiva.files.read(f"{meiva.skills.meiva_goal.path}/scripts/watch_idle.py")
     watcher = watcher.replace('TARGET_AGENT_ID = ""', f'TARGET_AGENT_ID = "{target_id}"')
     watcher_path = Path(f"goal-idle-{target_id}.py").resolve()
     meiva.files.write(str(watcher_path), watcher)
     watcher_session_id, _ = meiva.shell.run_background(
         shlex.join([sys.executable, str(watcher_path)]), timeout=21600, name="goal-idle"
     )
     ```

   Categories: **[omitted]** — a required piece is absent; **[misunderstood]**
   — present but does the wrong thing; **[slacked]** — a
   check or test is skipped, shallow, or fake-green. Keep a per-round log
   (verdict + defects + evidence) — it is the run record you report later.

   Repeat while continuation is authorized, until the goal is met or deliberately
   paused. A preserved partial result is a handoff, not evidence that the goal is met.

## Long tasks

Keep durable progress whether you work directly or delegate. For the supervision
pattern, these responsibilities are useful:

- **Worker keeps a progress file** in its OWN workspace (never the artifact
  repo), updated at the end of every round: `DONE` (files/features finished),
  `MISSING` (numbered against the goal), `CHECKS` (latest command results),
  and any pause decision with its resume condition. A
  compacted worker re-reads this file and its goal message to re-anchor — the
  run survives context loss. When executing directly, keep the same notes yourself.
- **Supervisor re-anchors on regression**: if the worker repeats finished work,
  asks for context, or reports items as done that its progress file lists as
  done already, its context was likely compacted — re-send the goal message and
  point it at its progress file instead of just listing defects.

## The watcher

`scripts/watch_idle.py` polls the target's status through the SDK until it reports
"idling" and messages you (`meiva.agents.send_message`) once when it does. An
already-idle target wakes you on the first read. The send is made
once (the SDK's own bounded retries are the only retry); a wake that lands in a
`host_runtime` / agent restart window is not redelivered. If the send fails the
watcher exits 2, so the loss surfaces in its exit notice and you re-launch it.
It is one-shot: re-launch it each round you still need to keep watching. A
failed status read — an error or an `"unavailable"` status — prints once and
retries on each poll; only `"idling"` wakes you.

## Topology

When using supervision, each idle watcher observes one target, so the shapes
compose with no extra machinery: launch one watcher per target to watch many
at once, or have several peers each watch the same target (e.g. specialist
reviewers, each judging a different aspect). Choose only the coordination the goal needs;
one agent working directly may be sufficient. No topology is required.
