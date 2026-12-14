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
