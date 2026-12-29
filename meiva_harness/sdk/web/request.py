"""Plan the model call that answers a prompt about a fetched page."""

from dataclasses import dataclass

from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort
from base.lm.web.providers.wire import Page


# meiva:note
# The model call that answers `prompt` about a page: model, effort and the two texts.
@dataclass(frozen=True)
class AnswerRequest:
    model: str
    effort: str | ReasoningEffort
    desc: str
    url: str
    material: str
    prompt: str


# meiva:note
# The model call that answers `prompt` about `page`. An explicit per-call `effort` wins over the
# configured web-fetch reasoning. The page is framed with its title and URL, and the model is
# told when the body was cut off.
def plan_answer(
    model: str, reasoning: str, page: Page, prompt: str, effort: str | ReasoningEffort | None
) -> AnswerRequest:
    cut = (
        "\n\n[The page was longer than the read limit and was cut off here.]"
        if page.truncated
        else ""
    )
    return AnswerRequest(
        model=model,
        effort=effort if effort is not None else reasoning,
        desc=f"{model} for {page.url}",
        url=page.url,
        material=f"# {page.title}\n{page.url}\n\n{page.content}{cut}",
        prompt=prompt,
    )
