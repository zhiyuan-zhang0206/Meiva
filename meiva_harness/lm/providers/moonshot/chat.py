"""Moonshot's chat model, with usage kept apart from the reply."""

from typing import Self

from langchain_moonshot import ChatMoonshot

from meiva_harness.lm.compat.provider_sdks.billed_chat import BilledChat
from meiva_harness.lm.compat.provider_sdks.openai_chat import openai_model_for
from meiva_harness.lm.compat.provider_sdks.usage_frames import UsageReport


class MoonshotChat(BilledChat, ChatMoonshot):
    def _reporting_to(self, report: UsageReport) -> Self:
        return openai_model_for(self, report)
