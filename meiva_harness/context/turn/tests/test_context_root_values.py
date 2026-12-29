from __future__ import annotations

from pathlib import Path

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult

from meiva_harness.context.turn.run import HarnessContext

# meiva:note
# A canary standing in for a real credential: the assertions below fail if any value the context
# holds reaches its printed form. It is never a real key, so a failing run is safe to paste.
_CANARY = "sk-CANARY-DO-NOT-LEAK"


# meiva:note
# Provider objects can carry credentials. The graph context displays a handle's type.
def test_the_repr_shows_what_a_field_is_and_never_what_it_holds() -> None:
    class _Model(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "canary"

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None,
            **kwargs: object,
        ) -> ChatResult:
            raise AssertionError("not called")

        def __repr__(self) -> str:
            return _CANARY

    context = HarnessContext(llm=_Model(), meiva_home=Path("/meiva-home"))

    printed = repr(context)

    assert _CANARY not in printed
    assert "llm=<_Model>" in printed
    assert "meiva_home=PosixPath('/meiva-home')" in printed
