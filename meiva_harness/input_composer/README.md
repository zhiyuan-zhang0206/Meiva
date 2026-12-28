# Meiva Harness input composer

Builds the text that Meiva Harness itself writes for its model: the system prompt
(`prompt/system_prompt.py`), the notes about its own execution (`prompt/context_notes.py`), and the
messages of claimed inputs (`chat_inbound.py`, `message.py`).

Everything that holds for an Agent on any harness is written by the Multi-Harness Runtime and arrives with the
input: [Standing context and Recall](../../meiva_meta_harness/docs/agents/harness/recall.md).
