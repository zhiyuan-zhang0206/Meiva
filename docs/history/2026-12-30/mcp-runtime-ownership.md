# MCP runtime ownership

The Host MCP daemon and CLI previously entered the Agent SDK to read local
server configuration. The same import brought in the SDK's Agent-process
bootstrap, even though these Host commands need only shared configuration and
transport.

Give the daemon its own planning, authentication and socket lifecycle under
MMHR. The configuration layers, shared timeout and desktop line transports
move to the shared host networking layer. Agent calls keep the same dynamic
namespace and select the appropriate transport in the Agent process. This
preserves one configuration reader for the daemon, CLI and SDK, including the
machine's override of bundled definitions. The daemon's launch command and
on-the-wire protocol stay stable across the move.

Sharing configuration through the SDK ties a Host process to Agent
initialization. Copying the configuration into the Host would make the Host and
Agent interpret the same machine file independently. In-process transport
sharing keeps one implementation while letting each entry point own its
lifecycle.
