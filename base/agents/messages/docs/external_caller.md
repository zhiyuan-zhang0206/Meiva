# External caller profiles

`MEIVA_CALLER_IDENTITY` is an opt-in JSON handoff inherited by a coding tool's
subprocess tree. `base.agents.messages.external_caller` validates it as an external-only
`CallerIdentity`; malformed profiles fail without falling back to human, system,
or inherited Meiva agent identity. The environment value is not a credential.

Example profile: `{"kind":"external_agent","subject":"codex","instance":"run-42"}`.
Claude Code uses subject `claude_code`. Set the profile once in the external
tool's launch environment, not separately for every generated command. Instance
IDs are short stable opaque identifiers of 1 to 20 ASCII letters, digits, dots,
underscores or hyphens (first character alphanumeric), for example `run-42`.
A raw 36-character UUID is not supported: choose a distinct short identifier;
the implementation never truncates and pretends it is the original session ID. Do not
place secrets, user names, paths, or prompts in the bounded instance field.

CLI send never consults the profile: its `--source` defaults to and accepts
only `user`, so an inherited `MEIVA_CALLER_IDENTITY` neither fills nor changes it.
SDK source selection prefers real hosted-turn context, then an
explicit external profile, then its established legacy actor. An external shell
cannot become its Meiva parent merely by inheriting `MEIVA_AGENT_ID`.

## Sending as an external agent

`meiva agents send` takes only `--source user`, which delivers the message as the
user; the CLI declares no external-agent source. See
[Asserted External Caller Identity](../../../docs/caller-identity.md) for when each source
applies. The SDK path (`meiva.agents.send_message` from a process whose
environment carries the profile) stamps the profile's source the same way.

The declaration is not a credential, so it adds no authorization scope, token
store or idempotency namespace.

The gateway `/mcp` endpoint forwards the `send_message` argument `source` to the HTTP
API unchanged; the API validates it (`validate_source`) and authenticates the caller like any other request.

The Codex and Claude launch wrappers accept `--caller-instance run-42` as an
explicit opt-in, placing a shell-quoted JSON profile only on the external child.
Omitting the flag leaves existing launch commands unchanged. Validate the
instance before touching files or creating sessions. Existing live canonical
Codex generations are adopted as-is; this option cannot retrofit a running
process environment.
