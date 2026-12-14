# Owner runtime model selection

Signed birth profiles fix the workspace boundary, executable and provider home.
The Owner checks the caller's live SDK authority and the permit's time window.
The model and effort belong to the child request so introducing a model does
not require issuing a new permit. The permit's historical parent list remains
part of its signed representation for compatibility.

Operators can replace the model and effort or change the external harness before
the next turn. An Owner-local SQLite record survives a service restart. The turn
queue and configuration endpoint share a per-agent lock so a turn claim cannot
race a configuration change. Clearing the override restores the birth settings and preserves switch metadata
for older turns.

A turn on another provider starts a new provider conversation at the switch
boundary. Prior turns keep their original provider records, and restart verifies
the last completed turn against the provider that produced it. The next turn
uses the effective runtime configuration independently of that verification.

# External Owner harnesses use Python CodeAct

The user chose the Meiva Python SDK as the capability interface for Claude
Code, Codex and Antigravity. A shared launcher and Unix socket allow the three
harnesses to use the same SDK interface and keep caller authorization at the
Owner.

Antigravity carries the instructions in the attested foreground prompt because
its ACP configuration has no separate developer instruction channel. Its
pinned file-read MCP scopes still allow the Owner to authorize a specific
workspace read without granting general shell execution.

Restricted Codex uses a limited proxy for the Owner socket. The filesystem
grant permits access to the socket directory, while the proxy grants the
specific Unix endpoint.
