from dataclasses import dataclass
from enum import StrEnum

from base.api_contracts.agent_contract import Harness


class UserToneVariant(StrEnum):
    STANDARD = "standard"
    GEMINI = "gemini"


@dataclass(frozen=True, slots=True)
class InputProfile:
    file_tool: str
    codeact_timeout: bool = False
    skill_inspection: str | None = None
    user_tone: UserToneVariant | None = None


INPUT_PROFILES = {
    Harness.MEIVA: InputProfile(
        "meiva.files.read",
        codeact_timeout=True,
        skill_inspection="meiva.help(meiva.skills.<path>)",
        user_tone=UserToneVariant.STANDARD,
    ),
    Harness.CLAUDE_CODE: InputProfile("Read"),
    Harness.CODEX: InputProfile("your shell's file-reading commands"),
    Harness.ANTIGRAVITY: InputProfile(
        "your native file-reading tool", user_tone=UserToneVariant.GEMINI
    ),
}
