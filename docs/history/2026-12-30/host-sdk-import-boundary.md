# Host and SDK import boundary

The Host launches Agent Code Mode processes and reads their results over process
boundaries. The Host previously imported the Agent SDK to obtain its own wire
types, credential reader, PTY client and skill index. Even a Host command that
only read configuration could enter the SDK's process initialization.

Each shared facility now has one implementation below the Host and Agent SDK.
The wire types and bounded socket transports preserve the deployed protocols.
Skill scans take the caller's provider roots because the Host and a live SDK
process have different inputs. Host-owned PTY execution and workspace-document
reading follow the Host that owns their effects.

Cross-process tests that directly import both applications live in the shared
test tree. The import manifest makes the resulting direction enforceable for
Host and tooling code, including their own tests.
