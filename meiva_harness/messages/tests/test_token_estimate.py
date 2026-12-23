from meiva_harness.messages.token_estimate import estimate_text_tokens


def test_large_code_and_multilingual_runs_preserve_weight() -> None:
    for text, weight in (("a" * 100_000, 36_000), ("\u6587" * 100_000, 95_000)):
        assert estimate_text_tokens(text) == weight
        assert estimate_text_tokens(" \t\r\n" + text + "\u2003\u00a0") == weight
