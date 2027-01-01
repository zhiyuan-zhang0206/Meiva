# Exclude the Local Bridge MCP from Host-managed sessions

A managed Agent already has the SDK and its shared desktop tools. The Local
Bridge gives independently launched sessions those capabilities after they
claim an Agent. A user-level Bridge connection can reach a managed session
through the vendor's normal settings, which makes the desktop tools appear
twice and offers calls that the Bridge rejects for that Agent.

Apply the rule at managed launch, using the Host's own endpoint URLs. This
preserves the normal user and project settings and catches aliases for the
same endpoint. Keep the Bridge catalog and caller validation in place for
independent sessions.

Claude's native session denylist prevents the connection itself. Tool
permissions alone still let the connector initialize and list its tools. For
Codex, the native effective-config read preserves the app server's precedence
rules, and disabling individual entries keeps the surrounding configuration.
Antigravity ACP reads the user MCP file before adding explicit session
servers, so it needs a private view of that file while sharing the normal
conversation store across processes.
