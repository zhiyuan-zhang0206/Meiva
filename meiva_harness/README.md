# Meiva Harness (`meiva_harness`)

The Meiva Harness (MH) runs an Agent's resident session in its own host child process.
The host owns one session and event reader per active agent. It injects commands on stdin,
consumes events on stdout, and projects committed evidence into its own database.

- **Launch spec.** The host writes a closed, private JSON spec ([launch contract](../base/api_contracts/harness/launch.py)) with the
  Agent identity, workspace, resolved settings, the environment from the
  [process table](../mmhr/host/env/docs/registry.md), and the path of the host
  credentials file named by `host.json`. The harness opens that file when the first chat or compact command needs the model and keeps the
  bound model for the session. The launch spec carries the file path and never embeds secrets. The process reads no `.env` and opens neither `host.db`
  nor `agent.db`; its SDK boot resolves web keys and every catalog `ProviderKeys` alias lazily
  from that credentials file through `MEIVA_NODE_HOME`. The SDK socket lives in the single
  `host_sdk_socket` field. The harness environment builder derives `MEIVA_HOST_SDK_SOCKET` for
  the process, its turn context and exec children. The stdio endpoint applies that environment
  before serving turns so `meiva.mcps` can discover the direct desktop sockets.
  `HarnessLaunchSpec` carries the OS account home, the Host state root and the Meiva data
  root as separate paths. It validates these paths and owns the SDK socket field.
- **Agent Runtime Protocol.** [ARP](../base/api_contracts/harness/arp/events.py) defines
  the shared events for Meiva Harness, Claude Code, Codex and Antigravity. MH
  uses the [JSONL codec](../base/api_contracts/harness/arp/jsonl.py) to read commands
  from stdin and send events to stdout. `SessionStarted` signals readiness.
  A chat command combines a batch under one input key and includes the original
  member envelopes for MH to render. Steer and interrupt target a live turn ID.
  Receipt, claim and loss events identify the input key. Draft and tool events
  feed the live view. Context usage is a separate observation, and the terminal
  event carries the committed turn.
- **Record.** The process owns `<MEIVA_HOME>/harness/state/agents/<uuid>/meiva_harness.db`: checkpoints, blobs,
  writes and `consumed_inputs(input_uuid, inbox_id, input_key, …)`. It ensures the
  [target schema](storage/schema.py) once before accepting its
  first turn. MH transactions and the MH record command require that schema version. The [record writer](storage/record.py)
  persists the consumed inputs and stop evidence. Checkpoints are keyed by the launch spec's
  `thread_id`, which is not the Agent's identity: the Host passes the number recorded in the
  Agent's `meiva_harness` entry when it has one, else the Agent's UUID. Every checkpoint seal with
  a `CONSUME` verdict writes its consumed inputs, and final-seal validation treats a final
  interrupt/stall seal as interrupted, never as a completion proof. A seal carries the
  turn, final flag, row verdicts, first stop and stop receipts. The `--records` command reads one versioned request and
  returns one complete batch. The session and record command use the same committed evidence
  encoder. A batch identifies committed turns, consumed inputs whose final seal is unavailable,
  turns whose checkpoint cannot be decoded with the requested inputs they took, and missing inputs or references, and carries the model calls made for the requested inputs. Damaged usage data is reported apart and hides no turn. Host reads reply bodies and work items from its projection.
- **Model calls.** Each finished call is written to `model_calls.db` beside the record and sent as
  `ModelCallFinished`, so the Host books it whether or not the turn ends ([LLM usage](lm/usage/README.md)).
- **One-shot model operations.** `--models` returns provider-free metadata. `--sdk-model` answers SDK understand and web
  read requests. Catalog discovery and provider execution use the shared contracts and
  [web transport](../base/lm/web/). The Host usage recorder loads its socket client when
  there is a completed model call to book. The CLI entry points are `meiva-harness` and `python -m meiva_harness.cli`.
- **Lifetime.** The child keeps stdin open across serial graph turns. Each turn has a
  fresh claim and stop scope and uses the latest checkpoint. Idle compaction runs the
  existing graph control transition and reports its outcome by command ID. A targeted
  interrupt or active stdin EOF uses the local stop authority and seals the resulting
  checkpoint. Idle EOF exits immediately. The process inherits its launchd unit group,
  and individual close uses the observed-tree stop plan with stdin EOF as its first request.
  A protocol validation failure ends the connection with a typed error.
- **Boundaries.** `tests/test_forbidden_imports.py` enforces that this package imports no host
  runtime module and no host/agent database store.

## Deployment

The locked `meiva-harness` wheel and shared SDK install in a real virtualenv under
`$MEIVA_HOME/harness/releases/<sha>/.venv`. `meiva update`
validates the release and switches `harness/current`.
Host releases select their own interpreter and leave the harness installation unchanged.

A Host names the absolute `harness/current/bin/meiva-harness` path in
`meiva_harness_executable`. It resolves the executable for each new session. A session's
execution children keep the interpreter of that session for their lifetimes.
