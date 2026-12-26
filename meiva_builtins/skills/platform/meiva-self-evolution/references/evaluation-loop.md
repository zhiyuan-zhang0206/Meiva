# Evaluating a proposed skill edit

Read this reference only for the task or mode selected by the skill entrypoint.
Run command examples from the original skill directory unless they specify
another working directory.

## Evaluation Loop (optimizing skill text)

The report tells the user what regressed. The evaluation loop goes further: it
**optimizes the skill text itself**, like backpropagation optimizes weights.

```
dataset  = training data      (real tasks + traces)
judgment = loss function      (a person reading before and after on the same tasks)
skill    = the weights        (the SKILL.md text under test)
iterate  = backpropagation    (run -> propose edit -> re-run -> keep the better)
```

For each skill that changed in the batch, run this loop (2-3 rounds):

1. **Pick tasks.** From the current batch (`$MEIVA_HOME/self_evolution/batches/<batch_id>/user-messages.jsonl`)
   and its linked agent timelines, select that skill's tasks. Only **replay-safe**
   ones can be re-run, so curate a small representative set (2-3 tasks) of pure
   read/compute tasks.
   The case-selection standard (**strong / diverse / representative**) and the
   fine-grained anti-cheat trace audit are in the `evaluation` sub-skill — read
   it before setting up or scoring a case set.
2. **Baseline.** Re-run those tasks with fresh agents under the current skill
   (see the async mechanics below) and keep the traces.
3. **Propose.** Spawn an analysis worker to read the worst traces plus
   the skill text, and propose one concrete edit to the SKILL.md.
4. **Edit.** Apply the proposed edit to the skill text (in a worktree).
5. **Compare.** Re-run the same tasks with fresh agents. Read before and after
   side by side, task by task: was the task done correctly, and with how much
   detour? Discard an edit that is not clearly better.
6. **Iterate.** Repeat 3-5 for 2-3 rounds, keeping the best version.
   Open that as a PR for the user to review — never auto-merge.

### Running the replays (async — spawn then gather)

A task run takes minutes, longer than one code block may run, so evaluation is two phases with a
wait in between: spawn a fresh agent per task prompt with `meiva.agents.spawn`, launch a
goal-watch watcher on them, and when they have idled read their timelines.
