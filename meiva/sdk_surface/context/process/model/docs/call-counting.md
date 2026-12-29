# SDK-call counting

Every public SDK entry is counted under the function's dotted name
(`meiva/sdk_surface/lifecycle/members/call_counting.py`). Nested public calls each count. Feature wrap layers share
one final installed recorder for the same public function. A call that raises still counts: it
really executed.

The execution child binds an `SdkCallTally` on its process-local `MeivaContext` only while agent
code runs, and returns it with the result as `sdk_calls`, which the timeline keeps and shows. The
recorder reads the tally when the call is admitted. Ordinary execution threads share the same
lock-protected counts. Calls before execution have no tally. The exec result returns the execution’s counts.

See the accepted public-entry counting decision in
`docs/decisions/engineering/design/simplification/2026-10-09-explicit-runtime-ownership-boundaries.md`.
