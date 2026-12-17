# SDK context roots: sampling owner generator and root values

The live event bus (`MeivaContext.bus` / `bus_factory`) was removed with `base/events`. Every
production `MeivaContext` root fills `rng`, `meiva_home` and `user_home`:
`agent/execution/child.py`, `schedules/jobs/entry.py` and `meiva/boot.py` (`launched_context` and
`OwnedBoot.new_context`).

What is left:

- Nothing outside tests reads `SamplingPolicyLike.rng` or `InertSamplingPolicy.rng` any more, so the
  property can go away with the sampling owner's `rng` attribute; the sampling decision draws from
  the owner's own generator.
- An AST test asserts that every non-test `MeivaContext(` (or `replace(context, ...)`) call that
  passes `clock_factory=` also passes `rng=`, `user_home=` and `meiva_home=`, so a root that forgets one fails in CI instead of at the first `require_*()`.

This document changes no runtime behavior.
