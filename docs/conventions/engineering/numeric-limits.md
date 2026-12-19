# Numeric limits: owner constants by default, exceptions marked

How this repo treats a number that bounds behavior — a limit, cap, size, count,
or window. Read before adding or reviewing one.

**Scope.** The rule targets numbers that bound *how many / how far / how big* —
where a reader will ask "why this value?" and an operator may want to move it.
Numbers that are not limits (slices like `[1:]`, format widths, arithmetic) are
out of scope.

## The default: one owner constant, reason at the value

A user- or operator-tunable value is a constant in the owning module, with:

- a comment stating **why the default is that number** and what changing it
  does — the reason lives with the value, not in a doc beside it;
- for a per-agent setting, a default next to its `AgentSlices` field in
  `base/host/env/agent_slices.py` and a per-agent overlay entry where the agent
  boundary validates it;
- consumers that resolve the value **at call time**, and a parity invariant: an
  unconfigured node behaves exactly as before the constant existed.

The agent-slice defaults (`base/host/env/agent_slices.py`) and model-tuning floor
(`base/lm/registry.py`) are the reference shape. The retired config plane's
per-field metadata no longer exists: a tunable with an operator use case gets a
`host.db` row and a CLI instead of a new global registry.

## The exception: a literal that stays

Some numbers must stay literals. An exception is permitted only when the number
is fixed by something outside the tuning surface — and then it carries a comment
saying **why it cannot be config, and what fixes it** (the spec, the upstream
constraint, or the internal invariant), with the marker string
`task #3696 exception inventory`.

The marker *is* the inventory — there is no second list to keep in sync:

```text
git grep -n 'exception inventory'
```

The permitted exception classes, with real sites:

| Class | Why it stays | Examples |
|---|---|---|
| Protocol / format specs | the number is the format; changing it breaks the wire | msgpack fixstr header byte (`base/agents/history/checkpoint_serializer.py`); short-SHA display width 7 (`base/daemon/health.py`) |
| External platform caps | the platform dictates it; any other value fails | a provider's payload length limit |
| Self-imposed transport / payload guards | bounds one request or read so a single call cannot park unbounded bytes | attach ceilings (`base/lm/attach/constants.py`); pty capture clamp (`base/sessions/pty/paths.py`) |
| Protective security / resource bounds | memory or abuse guard, not a tuning knob | battery read bound (`base/host/resource/reading.py`); search result cap (`meiva/web/__init__.py`) |
| UI micro-details | rendering density or truncation; a design decision per surface | timeline item previews and label clipping |
| Reference-script / tool defaults | these scripts run standalone; their knobs ARE their parameters — they never read cluster config | skill script defaults such as the gmail/sms query pages (`meiva_builtins/skills/`) |

A reference-script default follows the same discipline one level down: it is a
parameter or a documented constant with a comment stating why that number.
Why not cluster config: these scripts are reference code — read, copied, and run
standalone, sometimes outside the cluster they were written on — so the knob must
travel with the copy and be visible in the file, not live in cluster state the
script would have to fetch.

## Text-length budgets: one measurement, thresholds at their sites

Text-length budgets (characters, CJK-aware words, lines) measure through one
shared component, `base/packages/text_budget.py`; each threshold stays with the
site that enforces it: runtime surfaces (the `to_user` panel, memory
inheritance, the per-agent index) are config fields with the reason in their
description; lint and CI gates (OKF nodes, `AGENTS.md`, skills, skill
descriptions) are repo constants with the reason recorded in their node; the
memory pool's caps live in the pool's own pre-commit hook — a standalone script
whose comment states why (`MEIVA_MEMORY_INDEX_CAP`, 16000 characters ≈ 200
pointer lines; `MEIVA_MEMORY_NOTE_CAP`, 8000 — one atomic fact per note). See
[the component node](../../../base/packages/docs/text-budget.md).

## The review action

A naked limit/cap/number in a diff — no config, no marker, no source — is a
request-changes. Ask the three limit questions:

1. **Why this value?** The reason must be in the code (field `description` or the
   marked comment): capacity math, experience, upstream constraint, measured
   distribution. "It looked round" is not a reason.
2. **Can it be tuned?** If yes and it is user-visible: it is config. If no: say
   what fixes it, and mark it.
3. **Who aligns it?** The same semantic on two ends (host API / CLI / frontend /
   peer host) converges on one key or one constant with a single source — never two
   copies kept in sync by hand.

Do not add a switch "for symmetry" to a number no operator should move; an
exception with a stated source beats a knob nobody may touch.
