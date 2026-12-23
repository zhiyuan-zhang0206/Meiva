# Decision models live in base, apart from the chat catalog

## Context

Skill Recall and Memory Recall move from Meiva Harness to Meiva Meta-Harness, so that every
harness gets them and a machine without Meiva Harness still does. Both ask a decision model.
`decide()`, its catalog and its vendor bindings were in `meiva_harness/lm`, which the
Meta-Harness may not import, and every vendor that `skill_recall_model` can name has to stay
selectable.

The decision half shared four things with the chat half: the catalog builder, the vendor
packages of Google and OpenAI, the price book, and the usage logger. None of its bindings uses
LangChain or a vendor SDK; each is one JSON POST.

## Decision

`base/lm/decision/` owns the whole decision half: `decide()`, the vendor bindings, their static
registry, and `DecisionCatalog`, a frozen value with the models, the providers and their prices.
Meiva Harness builds that value first and carries it as `ModelCatalog.decisions`; its builder
still refuses a chat prefix that overlaps another vendor's decision prefix. The chat model
catalog, its providers and LangChain stay in `meiva_harness/lm`.

`decide()` writes its own `llm_usage` log row, with the field names every other call uses.

## Alternatives rejected

- **One vendor's REST call written again in the Meta-Harness.** Small, but it makes
  `skill_recall_model` mean different things in the two packages and drops the other vendors.
- **Move the whole model catalog to `base`.** The chat providers bring LangChain and the vendor
  SDKs, which the Meta-Harness neither needs nor should load.
- **Ask Meiva Harness for the decision over a process call.** Recall would again need Meiva
  Harness on the machine, which is what the move removes.
- **Keep decision prices in the chat catalog's `PriceBook`.** `decide()` would then need a chat
  catalog to price a call.

## Consequences

- Google and OpenAI each have two provider modules, one per kind of model, in two packages. They
  share no code: endpoint, wire shape and price differ.
- Tools that read or rewrite provider prices scan both provider directories.
- A reader that wants every declared price joins `ModelCatalog.prices` and
  `ModelCatalog.decisions.prices`.
