# Vendored skills

Skills under `meiva_builtins/skills/` that were **copied from an upstream source
and adapted**, rather than authored here. One row per vendored skill.

Vendoring is the settled posture for external capability packs: an unadapted
install carries machinery specific to whatever other tool it was written for
(cross-references by that tool's skill namespace, assumptions about that
tool's native features) that does not hold in Meiva, so we copy, strip, rewire
to `meiva.*` idioms, and own the sync cost.

Anything landed here is copied into every home by its Host
(`meiva/support/packages/skills/builtin_copies.py:builtin_skill_dirs`) without anyone running
`meiva skill scan` on it — so a vendored pack must be **read in full before it is committed**,
not merely copied.

## The license bar (2026-08-14)

A vendored pack ships from this repo under Apache-2.0, which means the row below
has to name a **license grant that actually covers the copied files** — a
published `LICENSE` in the upstream repo the files came from, or an explicit
grant in the files themselves.

"A similarly named skill elsewhere is Apache-2.0" is not that. The license of a
neighbouring skill is not evidence about the copied files.

Content extracted from a closed-source distribution does not become
redistributable by resembling something that is. Vendor from a source whose
license you can point at.
