# Passive Recall — Score-Gated Memory Notes on Wake-Up Turns

## Responsibility

Passive recall (`memory_recall.py`, decisions in `memory_note.py`) injects memory
notes into the context behind the standing head without the agent asking. The
standing head itself — the SystemMessage and the ordered context notes — is
[Standing Context](context-notes.md)'s
to state.

## Behavior

- Content-driven recall on **new inbound wake-up turns** (not agent-initiated search). The trigger gate skips machine-originated wake-ups (`watcher:` / `shell:` prefixes) and fires on user chat, peer-agent (`agent:`), scheduled (`schedule:`), and system inbound. **One search, scored by a decision model**: the gateway retrieves up to two top-matching chunks from each of the closest `memory_rerank_candidates` (50) notes, a decision model (`memory_rerank_model`) scores up to `memory_rerank_candidates` candidate chunks with recall-first wording and deduplicates by path keeping each note's highest-scoring chunk, and recall injects the notes scoring at least `memory_recall_inject_threshold` (0.40), best first, at most `memory_recall_inject_max` (6), each with the passage that matched. Vector search always returns its top-k, so the score threshold is what keeps clearly unrelated matches out of context; a turn where nothing reaches it injects nothing. Recall makes no model call of its own.
- Never fatal: a failed search (index or ranking model unavailable, or the gateway answering with an error status) → no-op, logged, and the next turn retries; the hook runs in `before_llm`, so an exception escaping it would end the agent process, not just the recall. There is no fallback to unscored vector order. Same-window `injected_paths` are sent in the search request's `exclude` list and dropped by the gateway before ranking, so already-injected notes require no ranking request and take no result slot.
- The agent's `passive_memory_recall_enabled` slice field gates the stage. Which hits are injected (`agent/graph/recall/memory_note.py:qualifying`: score threshold, cap, present in the local pool) and how the note reads (`render_note_text`) are `strict` functions over `SearchHit` values (path, description, score, chunk) that `passive_memory_recall` copies from the gateway's results; `passive_memory_recall` takes the local pool root as `memory_root` and reads which hit paths exist there. Its default, the threshold and the cluster opt-out are stated in [Memory Recall — Passive Memory Recall](../../../../meiva_builtins/plugins/meiva_memory/docs/memory-recall.md), not here.

## Entry Points

- `agent/graph/recall/memory_recall.py` — passive recall
- `agent/graph/recall/memory_note.py` — the pure injection decisions and note text

Parent: [Standing Context](context-notes.md).
