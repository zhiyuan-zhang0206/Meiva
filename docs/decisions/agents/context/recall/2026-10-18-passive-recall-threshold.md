# Passive recall injects at 0.72, not 0.80

## Context

`memory_recall_inject_threshold` decides whether a retrieved note reaches the
agent at all: the gateway scores every candidate (`jev-1.13.0`, the `recall`
question in `memory_indexer/rerank.py`), and passive recall injects the notes at
or above the threshold, best first, at most three. The 0.80 default came from
the 2026-10-11 benchmark.

That benchmark asked whether a *relevant* note ranks first; production asks a
different question — how often the agent ends up with anything. A replay of real
inbound messages through the production recall path (same question, same number of
candidates, same threshold) showed that at 0.80 a large share of turns stayed
silent although a usable note was available, most often at rank 1, with scores
clustered just below the threshold.

Ranking was not the problem, retrieval was not the problem, and the language and
type buckets (zh/en; prose/paths/identifiers) differed little. Retrieval quality
itself was good: a usable note was in the top five on most turns.

## Decision

Ship `memory_recall_inject_threshold = 0.72` as the default.

Measured trade-off on the same replay (lenient and strict judges): lowering the
threshold from 0.80 to 0.72 injects on many more turns and recovers much of the
missed recall, for a small loss of turn precision and a higher false-injection
rate.

## Alternatives rejected

- **Keep 0.80.** It is precise and leaves many answered turns silent, with the
  answer already at rank 1. The cost being avoided is a few hundred context
  tokens; the cost being paid is a rule the agent never sees.
- **0.70.** A little more recall for more false injection; the curve flattens
  after 0.72.
- **0.75.** The conservative middle: it recovers only part of the gap at part of
  the precision cost. Rejected because the marginal notes between 0.72 and 0.75
  are mostly usable and the cap of three bounds the noise.
- **A rank-shaped rule** ("inject top-1 at ≥0.65 when nothing reaches 0.80").
  Measured worse than a flat 0.72 on false injection, because when nothing scores
  well the top note is usually the wrong one.
- **Hybrid lexical retrieval.** A BM25 channel recovers very few turns; the
  misses are real (title-equals-identifier cases) but too rare to justify a
  second retrieval path today.
- **Rewriting the query before retrieval.** Recovers a few turns, concentrated on
  machine-formatted messages, and the notes it finds score below 0.80 — so it
  still needs this threshold change to have any effect. A later, separate change.
- **Re-wording the rerank question.** That is a different lever (precision of
  the score, not the cut point) and belongs with the memory dedup work.

## Consequences

- Each turn injects somewhat more notes and context tokens.
- Turn precision drops slightly and false injection rises. In exchange, recall of
  answered turns rises substantially.
- The 2026-10-11 benchmark no longer calibrates this field. It still calibrates
  `memory_dedup_candidates`, and `memory_write_dedup_threshold` keeps its own
  0.80 — the two thresholds answer different questions and now move separately.
- **Scope: the default only.** The setting is `cluster-pinned` and per-agent, so
  this changes the value an agent gets when nothing else pins it. Any host with
  `MEIVA_MEMORY_RECALL_INJECT_THRESHOLD` in its env, and any agent with a stored
  override, keeps 0.80 until that pin is changed. Rollout is a separate operator
  action, and the same replay should be run afterwards to confirm the
  false-injection rate stayed inside the measured band.

### How the numbers were produced

Each message got one search through `/api/memory/search` with `purpose=recall`, then two
independent judge passes (lenient: a judge with a written rubric; strict: the same judge
required to quote the sentence the agent would apply), a shuffled-pair control and a
hand-labelled sample.

Update 2026-12-23: the repository no longer holds the cases or the evaluator. Evaluation sets are
kept in private storage.
