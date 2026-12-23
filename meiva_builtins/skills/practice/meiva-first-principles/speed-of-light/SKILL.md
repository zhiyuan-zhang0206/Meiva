---
name: speed-of-light
description: "Derives the time floor for a verified outcome and removes avoidable waits. Use when turnaround or a critical-path delay is the problem."
---

# Speed of Light

Find the shortest defensible route to the requested result. Use the lower
bound under real constraints as the reference point. Start parallel work as
soon as its inputs and authority are in place.

## Derive the floor and measure the gap

1. **Define the verified finish.** Identify the result, the evidence needed to
   trust it, and any required authority for the final action. Work backward
   from that finish to the minimum operations, inputs, and decisions it needs.
2. **Derive the lower bound from those operations.** Trace what must follow what
   and what can overlap. The longest unavoidable chain sets a time floor.
   Shared capacity can raise it. Count transfer volume, throughput, round
   trips, external hold periods, and necessary reasoning and verification
   where they matter. Use a bound or range when uncertain and label its
   assumptions. If steps or spend are binding, derive their minimum separately
   from required operations and resource rates. Meeting that minimum may
   imply a different schedule.
3. **Calibrate what can run now.** Use
   [Capability and Timescale](../../meiva-workflow/capability-timescale/SKILL.md)
   when current model, tool, or verification capacity changes the feasible
   route. Use demonstrated throughput and access to choose scope and pace.
   Start feasible work now even if a historical plan allotted it a later
   week. Check contention and validation capacity before increasing concurrency.
4. **Explain the observed gap.** Use timestamps at the blocking transitions
   and compare actual wall time with the floor. Separate irreducible work,
   binding external constraints (such as required approval), and removable
   friction. Attribute overlap once on the critical path. Name the hard
   prerequisite behind each retained wait and proceed with other work while it
   holds. For an unmeasured gap, mark the unknowns and instrument the next run.

## Remove friction on the path to evidence

- **Overlap independent work.** Start independent reads, drafts, probes, and
  checks together within access and capacity. Feed downstream work the first
  usable inputs. Use the completion signal to unblock successors when one is
  available. Parallelize only where the resulting coordination and review
  costs still improve the outcome.
- **Match diligence to consequence.** Use the lightest model, tool, and check
  that meet the evidence requirement for reversible work. Apply deeper review
  and any required human authorization at the decision whose blast radius
  warrants them. Prepare its evidence while independent work proceeds.
- **Go to the source.** Read primary records or observed behavior directly.
  Keep shared state only where it supports recovery or coordination. Combine
  related confirmations into one decision with the necessary evidence.
- **Close the feedback loop early.** Run the smallest authorized real probe
  through the dependency most likely to change the next decision. Inspect the
  result before scaling. Recompute the bottleneck after removing it.

Judge speed at verified completion, including integration and preventable
rework. Preserve factual checks, meaningful failure handling, permission
boundaries, and quality. When reporting a timing claim, give the floor and
its assumptions, observed gap, next action, and any remaining binding wait.
For a simple task, take the verified fast path directly.

Use [Serious Engineering](../../meiva-serious-engineering/SKILL.md) for complex
software design and verification and
[Serious Research](../../meiva-serious-research/SKILL.md) for trustworthy
experiments and claims. Apply this skill when the elapsed path to their
evidence needs attention. Read [worked examples](references/worked-examples.md)
when overlapping stages or necessary external waits make a gap hard to explain.
