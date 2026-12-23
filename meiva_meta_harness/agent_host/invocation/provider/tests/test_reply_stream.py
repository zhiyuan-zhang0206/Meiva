from base.api_contracts.agent_contract import Harness
from base.lm.harness import TextDelta
from meiva_meta_harness.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts


async def test_draft_requires_the_harness_evidence_and_an_explicitly_public_first_line() -> None:
    received: list[tuple[str, str]] = []

    async def publish(block: str, text: str) -> None:
        received.append((block, text))

    drafts = ProviderReplyDrafts(Harness.CODEX, publish)
    await drafts.observe(
        TextDelta("turn", "before input proof", "early", "codex_reply"),
        "turn",
        admitted=False,
    )
    for event in (
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nunproven", "progress"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nwrong proof", "other", "agy_foreground_record"),
        TextDelta("unrelated", "MEIVA_DISPLAY_TO_USER\nwrong turn", "final", "codex_reply"),
        TextDelta("turn", "MEIVA_HIDE_FROM_USER\nprivate", "hidden", "codex_reply"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nlate prefix", "early", "codex_reply"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nlate attribution", "progress", "codex_reply"),
        TextDelta("turn", "MEIVA_DIS", "final", "codex_reply"),
        TextDelta("turn", "PLAY_TO_USER\nfirst ", "final", "codex_reply"),
        TextDelta("turn", "second", "final", "codex_reply"),
    ):
        await drafts.observe(event, "turn", admitted=True)
    assert received == [("final", "first "), ("final", "second")]


async def test_antigravity_flushes_bounded_early_text_only_after_same_block_proof() -> None:
    received: list[tuple[str, str]] = []

    async def publish(block: str, text: str) -> None:
        received.append((block, text))

    drafts = ProviderReplyDrafts(Harness.ANTIGRAVITY, publish)
    proof = "agy_foreground_record"
    for event in (
        TextDelta("turn", "MEIVA_DIS", "progress"),
        TextDelta("turn", "PLAY_TO_USER\nWorking ", "progress"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nUnproven", "private"),
        TextDelta("turn", "×" * (64 << 10), "overflow"),
        TextDelta("turn", "MEIVA_DISPLAY_TO_USER\nLate", "overflow", proof),
        TextDelta("other", "wrong turn", "progress", proof),
    ):
        await drafts.observe(event, "turn", admitted=True)
    assert received == []
    await drafts.observe(TextDelta("turn", "on it", "progress", proof), "turn", admitted=True)
    await drafts.observe(TextDelta("turn", " now.", "progress", proof), "turn", admitted=True)
    assert received == [("progress", "Working on it"), ("progress", " now.")]
