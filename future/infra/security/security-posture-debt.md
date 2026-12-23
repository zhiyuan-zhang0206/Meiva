# Cluster security posture — open debt (2026-08-02 assessment)

Open items only.

## Open debt

1. **World-readable `~/.meiva` files** — `logs/`, `workspaces/` and `memory/` are
   755/644 and can contain personal data; `.env` (600) and `secrets/` (700) are
   correct.
