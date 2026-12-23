# Host versioning — derived from the commit, no bump discipline

A cluster runs the commit its checkout holds. Nothing maintains a host version
number; `[project].version` in `pyproject.toml` is the repository's single product
version, bumped only at a release milestone.

## Cluster updates and client releases

A cluster updates from source. There are no release tags or channels for the cluster.

The native apps are released from `main` when a person dispatches `release-client.yml`; see the
[client release flow](../../../ui/app/docs/app.md#build-and-release).

## Content compatibility

There are no package manifests: the dynamic plugin engine and its `meiva-plugin.json`
(`engines.meiva` / `requires_commit` gates) are retired. Skills and MCP servers carry no
version claim the host enforces. Built-in content (`meiva_builtins/`) ships in the same
commit as the kernel it targets, so a checkout is always self-consistent; third-party
skills and MCP servers are checked by the supply-chain scan (`meiva skill scan`), not by a
version range.

## No bump discipline

There is deliberately **no** "bump a version on content-facing merges" rule: it would be a
number nothing else maintains.
