from base.host.env.agent_slices import HistoryDump

DUMP_DIRNAME = "message-history"


def workspace_section_hint(config: HistoryDump) -> str:
    if not config.history_dump_enabled:
        return ""
    return (
        f" Pre-compact message history is dumped under `{DUMP_DIRNAME}/` "
        "(JSONL, one message per line) — grep it to recover details lost to "
        f"compaction, e.g. `grep -rn 'keyword' {DUMP_DIRNAME}/`."
    )
