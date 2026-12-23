# Harness

A harness is the shell that runs the agent loop — Meiva's own runtime, or an
external CLI such as Claude Code, Codex or Antigravity. The model and
its provider are separate choices. `Harness` values: `meiva`,
`claude_code`, `codex`, `antigravity`.

## Choosing one at spawn

`spawn(..., config_overlay={"harness": "codex", ...})`. Without the key, the
child runs on the harness its parent runs on now. An unknown name, or a null, is refused before
any request is sent with `InvalidConfigOverlay`. Spawn sets the initial harness;
`spawn` has no separate `harness` parameter, and passing one is a `TypeError`.
`harness` is not a config field: it is read out of the overlay and stored in
the registry `harness` column only, never in `config_overlay` or `birth_config`.

The machine that will run the child checks the harness, model and effort against
its own live list, the one `meiva harness status` prints there. A refusal creates no
agent, and the error names the reason and what is available instead.

## Switching on restart

An agent's harness can be switched bidirectionally (`meiva` <-> external, or between external harnesses) on restart.
Name the target harness, model, and effort in the restart's config overlay.
The agent must be idle, and a mandatory `message` explaining the switch is required.

For a switch requested during the target agent's own turn, save a handoff and
submit the restart from outside the target session after it becomes idle.
The transition cleans up agent-owned shell sessions, so a shell belonging to
the target is unsuitable for tracking its own restart result.

After a transition, the Inspector shows the configured model until the new
runtime reports model usage. Earlier usage stays available for history and
billing.

`meiva.agents.send_message(agent_id, content)` wakes an idle agent on its current
harness.

`spawn` creates a fresh agent with its own history and the requested harness.

## Checking what this machine can run

`meiva harness status` reports local harness availability, binary paths, login evidence,
and model and reasoning-effort options.

- `harness`: which harness the row describes.
- `status`: `available` (installed, signed in, and live model options read),
  `unavailable` (not installed, or the CLI reports no sign-in), or `unknown`
  (installed, but the CLI's login state or live model options could not be read
  here).
- `reason`: one readable sentence explaining that status.
- `binary` and `on_path`: the executable this machine would start (the path
  PATH resolved, which is the symlink itself when there is one, not its target),
  and whether PATH led to it. `on_path=false` means only a conventional install
  directory held it, so a process started with a trimmed PATH may not find it.
- Model names and reasoning-effort options are shown for available external harnesses.
  The built-in runtime uses the shared model catalog.

The check asks the CLI for its login state under a bounded timeout and reads no
stored credential file: it starts no session and spends no quota. A sign-in it
cannot prove is reported as `unknown`, never as a guess.

The stored column and the birth rule:
[agent harness identity](../../../meiva_meta_harness/docs/agents/harness/harness.md).
