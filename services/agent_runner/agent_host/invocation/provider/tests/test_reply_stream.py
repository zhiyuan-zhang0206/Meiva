from base.api_contracts.agent_contract import Harness
from base.lm.harness import TextDelta
from services.agent_runner.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts


def test_draft_requires_the_harness_evidence_and_an_explicitly_public_first_line() -> None:
    received: list[tuple[int, int, str]] = []

    def publish(block: int, index: int, text: str) -> None:
        received.append((block, index, text))

    drafts = ProviderReplyDrafts(Harness.CODEX, publish)
    drafts.observe(
        TextDelta("turn", "before input proof", "early", "codex_final_answer"),
        "turn",
        admitted=False,
    )
    for event in (
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\ncommentary is private", "progress"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nwrong proof", "other", "agy_foreground_record"),
        TextDelta("unrelated", "MEIVA_DISPLAY_TO_USER\nwrong turn", "final", "codex_final_answer"),
        TextDelta("turn", "MEIVA_HIDE_FROM_USER\nprivate", "hidden", "codex_final_answer"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nlate prefix", "early", "codex_final_answer"),
        TextDelta(
            "turn", "MEIVA_DISPLAY_TO_USER\nlate attribution", "progress", "codex_final_answer"
        ),
        TextDelta("turn", "MEIVA_DIS", "final", "codex_final_answer"),
        TextDelta("turn", "PLAY_TO_USER\nfirst ", "final", "codex_final_answer"),
        TextDelta("turn", "second", "final", "codex_final_answer"),
    ):
        drafts.observe(event, "turn", admitted=True)
    assert received == [(4, 0, "first "), (4, 1, "second")]


def test_antigravity_flushes_bounded_early_text_only_after_same_block_proof() -> None:
    received: list[tuple[int, int, str]] = []
    drafts = ProviderReplyDrafts(
        Harness.ANTIGRAVITY, lambda block, index, text: received.append((block, index, text))
    )
    proof = "agy_foreground_record"
    for event in (
        TextDelta("turn", "MEIVA_DIS", "progress"),
        TextDelta("turn", "PLAY_TO_USER\nWorking ", "progress"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nUnproven", "private"),
        TextDelta("turn", "×" * (64 << 10), "overflow"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nLate", "overflow", proof),
        TextDelta("other", "wrong turn", "progress", proof),
    ):
        drafts.observe(event, "turn", admitted=True)
    assert received == []
    drafts.observe(TextDelta("turn", "on it", "progress", proof), "turn", admitted=True)
    drafts.observe(TextDelta("turn", " now.", "progress", proof), "turn", admitted=True)
    assert received == [(0, 0, "Working on it"), (0, 1, " now.")]
