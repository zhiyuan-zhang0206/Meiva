"""Gemini's chat model, with usage kept apart from the reply."""

from copy import copy
from types import SimpleNamespace
from typing import Self

from langchain_google_genai import ChatGoogleGenerativeAI

from meiva_harness.lm.compat.provider_sdks.billed_chat import BilledChat
from meiva_harness.lm.compat.provider_sdks.genai_sdk import genai
from meiva_harness.lm.compat.provider_sdks.usage_frames import ReportingGeminiApi, UsageReport


class GeminiChat(BilledChat, ChatGoogleGenerativeAI):  # pyright: ignore[reportUnsafeMultipleInheritance]
    # meiva:note
    # Restated because type checkers synthesize the signature from the first base's fields.
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)

    def _reporting_to(self, report: UsageReport) -> Self:
        if self.client is None:
            raise RuntimeError("ChatGoogleGenerativeAI built no API client")
        api = ReportingGeminiApi(self.client._api_client, report)
        call = copy(self)
        # meiva:note
        # The two parts of a client that a chat call uses. The model's own client keeps the
        # connections, and closes them.
        call.client = SimpleNamespace(  # pyright: ignore[reportAttributeAccessIssue]
            models=genai.models.Models(api),  # pyright: ignore[reportAny]
            aio=SimpleNamespace(models=genai.models.AsyncModels(api)),  # pyright: ignore[reportAny]
        )
        return call
