# Expose workspace paths through Agent identity

After workspaces switched to UUIDs, everyday shell commands still needed callers
to assemble paths by hand. The CLI uses the Host roster to resolve an alias or
UUID because the running Host owns placement. The Host reports whether each
Agent has a workspace so a Cloud client cannot be mistaken for a local runner.

The SDK moved the workspace accessor under `meiva.self` because it describes
the Agent and stays fixed as the logical working directory changes. File
operations still use the account home for relative paths when no Agent identity
is bound. The launcher exports a copy for shell scripts, keeping SDK resolution
anchored to the Meiva home and Agent identity.
