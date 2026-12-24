# Inspector Activity section

The panel's last section and its grid. The shell (layout, order, close
surfaces) is in [Inspector Panel](inspector.md),
the section list it hangs off in [section details](section-details/section-details.md),
and the reads behind it in [reads and refresh](queries-and-refresh.md).

One grid (no turn counts, exec outcomes, durations, TPS or active time — they came from `telemetry_events`, which has no consumer and no writer left). Cost is **two blocks, one per billing mode**, each naming its mode in
the label and printing the amount alone at four decimals: `Cost (subscription)` is
the list value a subscription covered and `Cost (API)` the metered money the
account is owed. **A block is rendered when its mode has a cost or an unpriced
call**; a mode the agent never ran has none. A mode whose calls were all unpriced
shows `N unpriced` in place of the amount, because "$0.0000" would say they were free. One agent can show both, because a restart can move it to another harness
while the ledger keeps every call under its id. An `N unpriced` sub-line appears
under the amount when that mode also has calls without a stored usage-time
price snapshot: those contribute 0 and are surfaced rather than hidden, never
silently partial. Then LLM calls; tokens in / out combined; cache-hit
percent (`N/A` when unmetered). Token counts roll `≥1000M` to `B` and past `1000B` to `T`. The section
header carries the window picker and the ⟳
([reads and refresh](queries-and-refresh.md)).

Parent: [Inspector Panel](inspector.md).
