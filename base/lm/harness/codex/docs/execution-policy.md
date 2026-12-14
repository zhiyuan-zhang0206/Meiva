# Codex execution policy

## Approvals

An `untrusted`/`on-request` policy makes the server send requests the bridge
must answer on the same pipe:

| request | answer |
|---|---|
| `item/commandExecution/requestApproval` | `{"decision": "accept" \| "decline"}` |
| `item/fileChange/requestApproval` | same vocabulary |
| `applyPatchApproval` (legacy) | `{"decision": approved \| denied}` |
| `item/permissions/requestApproval` | grants nothing (`{"permissions": {}, "scope": "turn"}`) |
| `item/tool/requestUserInput` | empty answers |

`approval_decision` is the single knob: `accept` (default) or `decline`. A
declined request is recorded as `TurnCompleted.permission_denials`, so "the model
said it did not run the command" is checkable rather than trusted.

## Sandbox: why `danger-full-access`

`codex` runs commands through bubblewrap. Ubuntu 24.04 ships
`kernel.apparmor_restrict_unprivileged_userns=1`, so bwrap cannot create a user
namespace and **every** command in `read-only` or `workspace-write` fails with
`bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted` — the model sees a
sandbox-start failure, not a command result.

The bridge therefore defaults to `danger-full-access` and treats the workspace,
not the sandbox flag, as the boundary. `workspace-write` works only on a host
without that AppArmor restriction; on Ubuntu it degrades to "no command runs".

`approval_policy` defaults to `never` for the same reason a headless bridge
cannot park: nobody is at the prompt. With `danger-full-access` and `never`,
`codex` never asks, and the bridge's approval path stays dormant until a caller
opts into `untrusted`/`on-request`. Both `thread/start` and `thread/resume` send
`cwd`, `approvalPolicy`, `sandbox`, and `config.shell_environment_policy.inherit = "all"`
so a resumed thread keeps the same execution policy and environment inheritance
instead of falling back to `read-only` with restricted network.

## Managed profiles and explicit Full Access

The default managed workspace profile pins workspace writes and disables web search and general command networking. An explicitly authorized Full Access
launch selects the separate `meiva-managed-full-access` profile with root
writes, networking, live web search and no interactive approval. Pass
`full_access=True` on `CodexWorkspacePolicy` with
`sandbox="danger-full-access"`, `approval_policy="never"` and
`approval_decision="accept"` on `CodexConfig`.

Both managed profiles pin the effective launch configuration and the server's
permission profile, sandbox, workspace, selected model and resumed thread ID
before sending model input. They disable configured MCP servers and unmanaged
features. `shell_environment_policy.inherit="none"` keeps the app-server
environment out of command tools. With an active SDK attachment, the policy
supplies the launcher, interpreter and socket explicitly in
`shell_environment_policy.set`. Restricted sessions use Codex's limited
network proxy with a single Unix socket grant. The Owner verifies this proxy
configuration and the socket directory's workspace sandbox grant.
The ordinary path uses the original sandbox request and shell environment
inheritance. It can select live web search with the app-server override
`-c 'web_search="live"'` while keeping `workspace_policy=None`.

Parent: [Codex app-server session bridge](codex.md).
