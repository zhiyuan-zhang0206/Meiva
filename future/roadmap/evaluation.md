# Evaluation — the hard prerequisite

Evaluation gates the north star: self-code-evolution cannot run without an objective scorecard
([`self-code-evolution.md`](self-code-evolution.md)). It is a large build of its own.

## What exists

- The `meiva-workflow` skill turns a raw task into a scoped one with a checkable result: `align` settles what the task
  is, `define-goal` states the outcome and its evidence, `evaluate` checks it.
- The `meiva-self-evolution` skill builds a dataset from real runs and compares two versions of a skill on replay-safe
  tasks.

Neither gives an absolute score, and nothing runs a benchmark such as SWE-bench.

## What is left

1. **A standing set of cases.** Store a captured task with its success criterion, so that it can be run again later.
   Today the criterion stays in the conversation where it was agreed.
2. **Task sources beyond coding.** SWE-bench gives a stream of coding tasks. Tasks from daily life (digest these people,
   book this appointment, buy this thing) have no benchmark. They come from a user's own days, which is why capture
   matters.
3. **A clean place to run a case.** A task that buys things or changes Meiva's own code cannot run on the bare host, and a
   grade is not repeatable without isolation. This and [Docker isolation](docker-sandbox.md) land together.

## Why it matters

A system that runs an online business by itself converges only if something says objectively whether a task was done
well. Without that score the loop optimizes nothing and can regress unseen.
