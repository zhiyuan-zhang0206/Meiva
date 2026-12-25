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
| `mcpServer/elicitation/request` | explicitly declined (`{"action": "decline"}`), logged at WARNING and recorded as a denial |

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

## Host sessions and CLI options

The host uses `workspace-write` with `never` when `harness_skip_permissions`
is disabled. When the host enables that setting, it uses `danger-full-access`,
`never`, and the `accept` approval decision, with live web search.

For `danger-full-access` with `never`, the bridge launches:

```sh
codex --dangerously-bypass-approvals-and-sandbox app-server --listen stdio:// \
  -c 'approval_policy="never"' -c 'sandbox_mode="danger-full-access"'
```

The host appends `-c 'web_search="live"'` for its Full Access sessions.
The launch and thread requests use built-in Codex settings, so a rollout can
be resumed by another Codex client without defining a Meiva permission profile
in that client's configuration. Shell tools inherit the app-server environment,
including the turn's SDK launcher, interpreter, and socket when attached.

Parent: [Codex app-server session bridge](codex.md).
