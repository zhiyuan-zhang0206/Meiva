"""Tags for framework notes shown in the runtime timeline."""

from enum import StrEnum


# meiva:note
# NoteTag is a closed cross-stack set: scripts/codegen/dump_frontend_constants.py generates its values into the frontend (constants-generated.ts), where every member renders as a lifecycle, memory or generic note marker, so a new member needs only its gateway timestamp classification. The value set itself is a wire contract, locked by value-set tests against silent renames.
# meiva:link base/agents/messages/docs/metadata-contracts.md
class NoteTag(StrEnum):
    SDK_HINT = "sdk_hint"
    AGENT_REPLY = "agent_reply"
    REPLY_VISIBILITY = "reply_visibility"
    NON_HUMAN_WAKE = "non_human_wake"
    COMPACT_REMINDER = "compact_reminder"
    COMPACT_FAILED = "compact_failed"
    HISTORY_DUMP = "history_dump"
    THINKING_DROPPED = "thinking_dropped"
    # meiva:note
    # Retained for historical checkpoints; no runtime hook emits this note.
    SILENT_IDLE_CONTINUE = "silent_idle_continue"
    MEMORY = "memory"
    MEMORY_WRITE_CHECK = "memory_write_check"
    TO_USER_SOFT_LIMIT = "to_user_soft_limit"
    LIFECYCLE_TERMINATE = "lifecycle_terminate"
    LIFECYCLE_RESTART = "lifecycle_restart"
    LIFECYCLE_RELEASE = "lifecycle_release"
    LIFECYCLE_INTERRUPT = "lifecycle_interrupt"
    LIFECYCLE_RESURRECT = "lifecycle_resurrect"
    HEARTBEAT = "heartbeat"
    # meiva:note
    # Retained for historical checkpoints; no runtime hook emits this note.
    SECURITY = "security"
    CONTEXT = "context"
    # meiva:note
    # A harness turn died before it produced a single word, and the inbound that started it was
    # consumed by the queue's at-most-once rule. The note is the only place that loss is visible.
    TURN_LOST = "turn_lost"
    AGENT_ID = "agent_id"
    AGENT_MEMORY = "agent_memory"
    INHERITED_MEMORY = "inherited_memory"
    PROJECT_SKILLS = "project_skills"
    PRELOADED_SKILLS = "preloaded_skills"
    NEW_SKILLS = "new_skills"
    SKILL_RECALL = "skill_recall"
    EXEC_TIMEOUT = "exec_timeout"
    TIMEZONE = "timezone"
    SDK_EXPAND = "sdk_expand"
    WORKSPACE_HYGIENE = "workspace_hygiene"
    PERSONAL_DREAM = "personal_dream"
    AGENT_TERMINATED = "agent_terminated"
    HARNESS_SWITCH = "harness_switch"
