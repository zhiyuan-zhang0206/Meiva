# Asserted external caller identity

An agent outside Meiva (Claude Code, Codex, an MCP client) that sends a message to
an Meiva agent chooses one of two attributions through the `source` field:

| `source` | The target reads it as | When to use it |
|---|---|---|
| `user` | an ordinary user message, no sender label | the external tool speaks *for* the user (the user drives Meiva through Claude Code) |
| `external_agent:<subject>[:<instance>]` | a system note from an unidentified agent | the external tool collaborates *beside* the user and the user stays a separate party |

`CallerIdentity` is the bounded value object behind the second form. `subject`
and `instance` are 1 to 20 characters of `[a-zA-Z0-9_.-]` starting alphanumeric;
unknown fields and malformed identifiers are rejected at every boundary
(`validate_source`: the CLI parser, the gateway message/system-note/lifecycle
schemas, the spawn prompt source, the direct inbound writers). No secrets or
human identity belong in an instance identifier. `external_agent:codex:run-42`
is an example; a raw 36-character UUID is not accepted.
The shared caller parser also recognizes the retired `unknown:` namespace and
rejects it before persistence or lifecycle dispatch; it never falls back to
`user`. Other lifecycle audit labels remain opaque.

The declaration is self-asserted. It is not an authenticated principal,
capability, transport, request ID or Meiva agent identity, and it grants no
authority. `source=user` is equally an assertion: whoever holds the gateway
credential can already send as the user, and the server-recorded credential and
transport facts (`inbound-provenance`) are the audit evidence, not the label.
An asserted caller stays distinguishable from free human chat. Managed agent
identity comes from the authenticated principal.

Chat and lifecycle inbound writes persist the parsed object in the existing
JSONB `payload.caller_identity` sidecar. Audit events carry the same reserved
structured attribute. Conflicting or malformed reserved metadata is rejected
before writing and other payload fields are preserved; chat reconciliation
normalizes the sidecar the same way as insertion, so retries compare the same
immutable payload. Other sources receive no inferred identity.

## Where it is read

- **Target agent**. MMH places the message inside a system note in the user role.
  The heading identifies it as a peer message from an unidentified
  agent and carries the optional timestamp. Managed agent identities use the
  available UUID, alias, and label. Free chat under `user` carries the bare
  timestamp header when enabled.
- **Context breakdown**: an external-agent message is bucketed with peer agent
  messages (`agent_messages`); `user` is `user_input`.
- **Timeline / UI**: the inbound row carries `source`; the web timeline shows a
  declared external agent as its own sender kind, not as the human or system.
- **MCP**. A connected agent sends as its registered identity. See the
  [external agents guide](../../meiva_builtins/skills/platform/meiva-guide/external-agents/SKILL.md)
  for the MCP caller contract.

Never wrap external provenance in `system:*` or `agent:*`. A caller field
accepted by an HTTP schema but discarded before persistence is not structured
audit storage. Shared cluster credentials cannot prove the caller label:
authorization and idempotency scopes derive from actual server-bound
credentials, not this object.
