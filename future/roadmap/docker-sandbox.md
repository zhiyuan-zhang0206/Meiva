# Docker isolation — a disposable containerized Host

`execute_code` runs in a child process of the agent's harness, and `meiva.shell` commands run on the bare host. Nothing
isolates them. The isolation this item needs is **not** a small sandbox around each agent. It is **a whole disposable
Meiva inside one container**: a Host, its web server, the harnesses and a few agents, thrown away afterwards.

## Why this unit

Run an evaluation task or a self-evolution run inside the container, grade it, and discard the container. A destructive
task ("buy this", `rm -rf`) or a bad change to Meiva's own code cannot reach the machine or the real Host. A Meiva
deployment is a Host with its own home, so the container boundary falls where the product already has one.

## What is left

1. **The container itself.** The repository has a CI image (`.github/ci-image/`) and no image that starts a Host. An
   earlier multi-host test rig did this for the previous architecture and is gone. A Host keeps everything in SQLite
   files under its home, so the image needs no other service. What needs work is the supervisor: `meiva-root` drives
   launchd, and Linux units are a reserved interface.
2. **A way to run a task in it**: start a clean container, deliver the task, collect the record, remove the container.
3. **Promotion on pass.** A change that passes inside the container ships through the normal path: pull request, CI,
   merge, `meiva update`. The container is where it is tried.

## Scope

A container protects the machine and the real Host. It does not isolate one agent from another inside it, and these uses
do not need that.

## What it unblocks

1. **Permissions and approvals** gain force once code is confined. The likely shape is a boundary per container, not a
   prompt per tool.
2. **Self-code-evolution** ([`self-code-evolution.md`](self-code-evolution.md)): a safe place for Meiva to rewrite and
   test itself.
3. **Writing on a peer's machine**, which [`non-goals.md`](../../docs/conventions/non-goals.md) defers until there is a
   sandbox boundary.
