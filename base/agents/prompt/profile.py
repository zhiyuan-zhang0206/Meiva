from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from base.api_contracts.runtime.agent.agent_contract import Harness


class UserToneVariant(StrEnum):
    STANDARD = "standard"
    GEMINI = "gemini"


@dataclass(frozen=True, slots=True)
class InputProfile:
    file_tool: str
    file_tool_expands_home: bool = True
    code_mode_timeout: bool = False
    skill_inspection: str | None = None
    user_tone: UserToneVariant | None = None
    # The API returns text before a tool call as a `thinking` block holding only a summary of it.
    summarizes_text_before_tools: bool = False
    # The CLI tells the model of a server restart whenever it loads a session, whatever was running.
    reports_restart_on_load: bool = False


INPUT_PROFILES = {
    Harness.MEIVA: InputProfile(
        "meiva.files.read",
        code_mode_timeout=True,
        skill_inspection="meiva.help(meiva.skills.<path>)",
        user_tone=UserToneVariant.STANDARD,
    ),
    Harness.CLAUDE_CODE: InputProfile("Read", summarizes_text_before_tools=True),
    Harness.CODEX: InputProfile("your shell's file-reading commands"),
    Harness.ANTIGRAVITY: InputProfile(
        "your native file-reading tool",
        # It refuses `~`: "failed to parse path: ~/.meiva/vault/memory/MEMORY.md must be an absolute
        # path: path is not absolute".
        file_tool_expands_home=False,
        user_tone=UserToneVariant.GEMINI,
        reports_restart_on_load=True,
    ),
}


def display_path(path: Path, *, home: Path, harness: Harness) -> str:
    """How an Agent is shown a path: `~` stands for the user's home where its file tool takes that."""
    if INPUT_PROFILES[harness].file_tool_expands_home and path.is_relative_to(home):
        return f"~/{path.relative_to(home)}"
    return str(path)
