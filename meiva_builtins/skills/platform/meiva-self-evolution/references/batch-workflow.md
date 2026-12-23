# Trace collection and regression mining

Read this reference only for the task or mode selected by the skill entrypoint.
Run command examples from the original skill directory unless they specify
another working directory.

## The batch flow

```
collect dataset -> detect what changed -> mine bad runs + analyze -> (replay) -> report
```

Helper scripts live in `scripts/` (hyphenated skill dir, not importable — run as
scripts with bare `python`, PATH-resolved to this checkout's venv). Output
lands under `$MEIVA_HOME/self_evolution/` (private per deployment), not in the repo.

### 1. Collect the dataset

```
python <meiva-self-evolution folder>/scripts/collect.py --days 7
```

It reads every host through `meiva agents ls` and `meiva agents timeline`, and
writes `$MEIVA_HOME/self_evolution/dataset/<stamp>.jsonl` with
`<stamp>.coverage.json` beside it. `--from`/`--to`, `--agent` and `--skill`
narrow it. Each record holds one Agent's task prompt, transcript, the skills it
read, the objective signals (turns, tool failures, compactions, follow-ups,
corrections, peer feedback) and a rule-based `label` of
**ok / fumbled / failed / unknown**. The fields and label rules are in
`docs/collection.md`.

Exit 1 with `INCOMPLETE` means some of the cluster was not read. Say so in the
report, with the hosts and Agents named; do not read the dataset as complete.

The dataset holds real conversations. Keep it in `$MEIVA_HOME/self_evolution/`;
never copy it into a repository, issue or PR, and quote no more of it than a
finding needs.

Collecting is the point on its own — grow the dataset on every batch, even in a quiet one.

### 2. Detect what changed

Kernel-resident skills and features (L4 of the modification model —
`docs/decisions/extensions/skills/2026-08-19-four-layer-modification-model.md`):

```
git -C <meiva-checkout> fetch -q origin
git -C <meiva-checkout> log origin/main --since='1 day ago' --name-only --pretty='%h %cI %s' -- meiva_builtins/skills/ meiva_builtins/features/ .agents/skills/
```

`<meiva-checkout>` is any git clone of the kernel repository; the running release
(`<host_home>/current`) is not a git working tree.

External extensions (L1–L2: installed skills and MCP servers) never appear in the kernel
repo's log. Sweep the install registry too:

```python
import json
from datetime import UTC, datetime, timedelta
from base.paths import meiva_home
home = meiva_home()  # $MEIVA_HOME, else ~/.meiva
cutoff = (datetime.now(UTC) - timedelta(days=1)).isoformat()
reg = json.loads((home / "installed.json").read_text())  # install registry
print([p["name"] for p in reg["packages"] if (p.get("updated_at") or "") >= cutoff])
```

(When the cluster registry lands, its version-change feed replaces
this per-machine sweep.)

For each batch, list the skills/features whose files changed in the past day,
with dates — these are your suspects. On Monday, use the past week's changes.
If nothing changed, write a short report noting the dataset grew and stop early.

### 3. Mine the bad runs and analyze

```
python <meiva-self-evolution folder>/scripts/mine.py   # the folder meiva.help(meiva.skills.meiva_self_evolution) prints
```

Clusters the newest dataset's `failed`/`fumbled` runs by the skill they read and
prints a markdown digest: which agents, what went wrong.

For each cluster that (a) has several bad runs AND (b) overlaps a skill/feature
that changed in the active window, ask the original agents directly (80% of
signal), then spawn one deep-dive worker with `meiva.agents.spawn` for the
remaining 20%:

- Give it the skill name, the agents, the dataset path
  (`$MEIVA_HOME/self_evolution/dataset/<stamp>.jsonl`), and that skill's `git diff`
  for the active window.
- Task it: read the runs' `transcript` in the dataset file and the skill's
  SKILL.md + diff. Did this skill's change cause the failures? Name the root
  cause and the exact edit that would fix it; reply in 3-5 lines.
- The worker reads the dataset file directly — the full transcript is in it, no DB access.

Collect each worker's output from `meiva.agents.get_last_message(worker).text`. Attribution
comes from what the run's tool calls read — a strong suspicion, confirmed by the
worker reading the real trace.

Write findings to `$MEIVA_HOME/self_evolution/proposals/<window>-<skill>.md`:
phenomenon, real agents, root cause, concrete fix. For recurring corrections
or persistent-system friction, apply the
[RL bias diagnosis and mitigation ladder](rl-bias-heuristics.md) before choosing
the fix; include the suspected bias, selected level, and evidence that earlier
levels cannot cover the need.

**Optional deep dive.** The dataset's transcript is usually enough. When a
finding hinges on something a transcript cannot show — where the time went or why
an exec died — read the run itself:
`meiva.help(meiva.skills.meiva_guide.troubleshooting)`. Reach for it per finding,
not per run.

### 4. Re-run to verify (optional, off by default)

Only when a specific proposal is worth confirming empirically. The dataset's
recorded outcome is the "old" baseline; re-running the same task under the
current tree is the "new" side — via the Evaluation Loop's spawn path
(spawn fresh agents on the task prompt through the SDK). A clean A/B, not
a verbatim replay: a fresh agent gets only the task prompt, never the
original transcript.

Only the **replay-safe subset** is ever re-run — tasks whose tool calls are
pure read/compute (the replay-safe rule). The OS and
network are not sandboxed, so tasks that ran a shell command, sent a message,
edited files, or hit an external API are skipped. Skip this step unless a
proposal earns the cost. Leave degenerate or side-effecting replays out of the
mean.

### 5. Report

Write `$MEIVA_HOME/self_evolution/reports/<window>.md`:

1. **Dataset** — runs collected in the batch or Monday summary (ok / fumbled / failed / unknown), coverage gaps, batches accrued.
2. **Changes** — skills/features that changed in the active window.
3. **Findings** — per confirmed regression: skill, real agents, root cause,
   the fix, and (if run) the before/after comparison. Mark fixes you are opening as PRs.
4. **No-signal changes** — changes with no related regression, so the next
   batch or Monday summary knows they were checked.

Deliver the report through the configured reply protocol, for example:
"Self-evolution: <N> changes, <M> suspected regressions. Report: <report path>".

Use Ask separately when the report needs a user decision.

For a high-confidence skill fix, open a PR to `main` following the
`meiva-self-development` skill's workflow (PR title without an `[Meiva-<id>]`
prefix). Do not merge it yourself —
leave it for the user to review.
