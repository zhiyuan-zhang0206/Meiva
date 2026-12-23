# Worktree reclaimer

`scripts/host_ops/worktree_gc` reclaims a checkout's merged, clean, aged worktrees
and nothing else. It exists because large worktrees accumulate and fill the disk
when nothing reclaims them until a person notices: judging which trees are safe to
remove is not enough without something that acts on it, unattended.

```bash
python -m scripts.host_ops.worktree_gc --dry-run          # say what would go
python -m scripts.host_ops.worktree_gc --root ~/Meiva
python -m scripts.host_ops.worktree_gc --report-hours 24  # the skip-reason tally
```

Every path and threshold is a flag, so one copy runs against a live volume and
another against a fixture. Four paths have no default: `--probe`, `--probe-ledger`,
`--ws` and `--hold`, or `WORKTREE_GC_PROBE`, `WORKTREE_GC_PROBE_LEDGER`,
`WORKTREE_GC_WS` and `WORKTREE_GC_HOLD`. A run that lacks one stops with an error
before it looks at a tree, because a guessed hold file that is absent would read as
"nothing is held". The hold file and the never-list must also exist and be readable;
an empty `{}` and an empty file are how a run says there is nothing in them.
`--probe ""` says this run has no snapshot judge. The commands
above assume the four variables are set. That is not a testing convenience: it is what makes
each judgement below answerable by a test.

## The four brakes

**The disk gate.** Two independent readings of one fact, either of which opens
it: fewer than 30 GiB free, or the volume at or above 85 % used. Above both, a
round reclaims nothing and says so.

**The look/act split.** The judge — the probe, the blind check, the tree list and
the surface check — runs on every round whatever the gate says. A judge that went
blind must be discovered while the volume is comfortable, not on the night the
disk is full. Only the reclaim path (one `gh` and one `du` per tree, then the
deletion itself) waits for the gate. Someone reading the code later will ask why
the probe runs with the gate closed; this is why.

**The moment-of-deletion re-check.** The probe's verdict is a snapshot. Between
that snapshot and `git worktree remove` a tree can become dirty, gain a live
process, gain a commit, or its PR can stop being merged, and a tree can vanish
under a waiter. Re-deriving the whole table is right for a human
checking one tree and too heavy for a loop that has already swept, so the gate
re-reads only the facts that can change. If the probe ever grows a new blocking
condition, it belongs here too.

**Two cool-offs.** "The tree is older than an hour" is not a guard against
deleting work in progress. A tree can be reclaimed minutes after its PR merges,
while its result is still being read, although its last commit is old enough to
pass every age guard. The merge happens in the shared checkout, so the
tree's own last commit never moves when it matters most — only `mergedAt` sees
that clock. Hence 30 minutes on the merge and 60 on the last commit: the second
is the probe's own freshness guard, so a round running without the snapshot
judge is never looser than one that has it.

## Scope: what may block, and what may only report

A **repo-scoped** fact is reported on a line of its own and may never veto one
tree. `git stash` lives in the shared repo, so letting one entry block would freeze
every tree under it; the stash inventory now answers the only question that matters —
how many, how old the oldest is, and whether the commit each was taken on still
has a tree that contains it — on a line that cannot block.

Only **tree-scoped** facts block: the directory is gone, the working tree is
dirty, a rebase/merge/cherry-pick is half-finished, HEAD moved off the snapshot,
a process names the tree, the tree holds the default branch, its PR is no longer
merged at this tip, or one of the two cool-offs is still running.

A detached HEAD is a question, not a verdict. It has no branch whose PR could
prove the work is merged, so the answer comes from the commits instead: a head
that is an ancestor of `origin/main` holds nothing main lacks, and the tree is
eligible on the same terms as a merged branch. Only a head main does not have —
or one that cannot be compared, because `origin/main` is missing — stays
blocked. A stale `origin/main` can hide a merge and so keep a tree; it can never
invent one, so this rule's only possible mistake is the safe one.

A hold another agent keeps is consulted and never rewritten: it is not this
tool's state, and the bookkeeping that expires it stays where it belongs.

## Emptiness is the bug, not the quiet

A probe that reads nothing prints the same thing as a repo with nothing to
reclaim. A probe that loses its row append for trees that exist (for example by
moving it inside the path-gone branch) reports `trees: []` while trees stand
there, and every round skips as "no candidates". The
round therefore compares the probe's rows against `git worktree list`, and a
mismatch is reported in the round's output every round, not a quiet night. Deleting on the deletion gate alone in
that state needs `--allow-blind-judge`; without it the round only reports.

The same asymmetry, in the other direction: a probe that is not installed is a
known absence rather than a failure, and so is a ledger nobody is writing. Both
degrade to the deletion gate and say which of the two reasons it was. Raising
instead would cost the whole root on a machine that simply has no probe.

## Two surfaces

`git worktree list` is the only enumeration this tool may act on — a directory is
not evidence that a tree is registered. But the two surfaces disagree in ways
worth reporting:

* a registered tree whose directory is gone (a zombie registration; `prune` clears it);
* a directory whose `.git` points into this repo but that nothing registers (a
  ghost that holds disk and that no `prune` will ever free);
* a directory whose `.git` resolves elsewhere (another repository's worktree —
  healthy trees of a different checkout can share a parent directory, and a
  parent-directory diff would delete live work);
* an entry that is not a worktree at all.

The last two are reported as foreign and never touched.

## Several roots

`--root` is repeatable: several checkouts on the same volume (for example the
shared development checkout and a separate deploy checkout) are swept in one round. Branch refs are never deleted in any
root: `worktree remove` deletes no ref, a ref costs a few hundred bytes, and the
tree can be rebuilt from it in seconds — deleting it was the only irreversible
half of the operation.

## What a round leaves behind

One ledger line per decision that reached a tree, appended in the order the
decisions happened, plus one summary line per round. The per-tree line is what
makes "the cool-off works" checkable rather than claimed; `--report-hours` is one
groupby over it.

The output is a contract with the schedule that runs this: a new column in the
per-tree line silently stops an alert's regex from matching, so the
one-line `tally: ...` summary exists and is the thing to grep.
