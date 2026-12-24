# Self-evolution collection

`collect.py` builds the dataset that feeds the loop described on the
[skill page](meiva-self-evolution.md). It reads through the `meiva` CLI only:
`meiva agents ls` names every Agent in the cluster, and
`meiva agents timeline` is paged from the start for each Agent whose
`last_active_at` is not before the window. An Agent listed without one is read
too, since that does not say it did nothing. The rest are counted in
`inactive_agents`, which is no gap. An Agent whose label starts with `TEST-` is left out
unless `--agent` names it.

Parent: [meiva-self-evolution skill — Mining regressions from real runs](meiva-self-evolution.md).

## Arguments

`--days N` (default 7) or `--from DATE`, with `--to DATE` (default now);
`--agent ALIAS_OR_UUID` (repeatable); `--skill NAME` keeps only the runs that
read that skill.

## Output

Each call writes two new files under `$MEIVA_HOME/self_evolution/dataset/`,
readable by their owner only:

- `<stamp>.jsonl`, one record per Agent that replied or called a tool inside
  the window;
- `<stamp>.coverage.json`, the window and everything that could not be read.

The dataset holds real conversations and whatever secrets they contain. It
stays in that directory.

## Coverage

Collection sums over hosts, so a missing part is named and never treated as
normal. A host that does not answer, a roster row the CLI skipped, an Agent
whose timeline cannot be read and an `--agent` name that matches nothing are
listed in the coverage file, printed to stderr under `INCOMPLETE`, and make the
command exit 1. The records that were read are still written.
`incomplete_bodies` counts items of the recorded Agents whose body the timeline
did not hold in full.

## Record

The fields are owned by `scripts/record_shape.py`.

- The task is the first message that reached the Agent (from a person, a peer or
  a schedule), however long before the window it arrived. A run with no such
  message has `unknown_reason = "no_task"`.
- Everything else comes from the items inside the window. Later messages from a
  person are follow-ups, or corrections when they match a redirection keyword.
  A peer other than the sender of the task counts as peer feedback when its
  message matches such a keyword.
- `tool_failures` and `ended_in_failure` use the timeline's `tool_is_error`. A
  tool output that does not say is not counted either way.
- `skills_touched` names the skills a tool call read: a suspicion, not proof the
  Agent followed them.
- `transcript` leaves reasoning out and cuts each line at 4000 characters.

## Label

`scripts/label.py` applies these rules in order:

1. `unknown`: the record has an `unknown_reason`.
2. `failed`: the last thing the Agent did was a failed turn or a failed tool
   call, with no reply after it.
3. `fumbled`: a correction, peer feedback, two or more follow-ups, tool
   failures numbering at least three and at least a tenth of the turns, or three
   or more compactions.
4. `ok`: none of the above. It does not mean the work was good.
