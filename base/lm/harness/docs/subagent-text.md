# Parent context and sub-agents

The parent timeline shows what the parent model can see in its own session. This includes the
parent's spawning tool and result, plus system messages actually returned to the parent. A CLI's
sub-agents have separate contexts and lack Meiva identities and inboxes. Their internal text,
thinking, tool calls and results stay in their own contexts.

- Claude Code tracks tasks and handles task completions before dropping frames with a child
  `parent_tool_use_id`. The provider's task completion can wake the parent and identifies its
  originating tool call when the provider supplies one.
- Codex tracks child threads and their lifecycle using structured collaboration metadata. The
  parent rollout records real completion messages with provider-supplied origin metadata.
- Antigravity resolves `invoke_subagent` and deferred parent replies from the parent transcript
  and parent descriptors. The trajectory RPC provides bounded descendant liveness checks.
  The parent session leaves child transcript files unopened.

The live sink and the cold reader project the same parent record. Historical external epochs
read a bounded window of that record. Codex also supports reading a compressed parent rollout.
See [reading a record](transcript-projection.md).

This is about text. The model calls of sub-agents are paid for by the same Agent, so the Host does read
their files for [token counts](../../../../meiva_harness/lm/usage/README.md#external-clis).

Parent: [harness](harness.md).
