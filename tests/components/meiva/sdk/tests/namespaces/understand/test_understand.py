# meiva:note
# `meiva.understand` end to end over deps built from the test configuration: files are real
# files under `tmp_path`, and the model of each content type is scripted behind the real provider
# factory. Which call a target becomes (model, effort, media knobs) and which model a mix of types
# is routed to are asserted on values in test_understand_calls.py; these tests cover the shell:
# what reaches the model, which model answers, and how failures surface.

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, cast

import pytest
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage
from PIL import Image

from meiva.understand import UnderstandError
from tests.components.meiva.sdk.tests.namespaces.understand.provider_support import (
    UnderstandHarness,
    image_block,
)
from tests.components.meiva.sdk.tests.namespaces.understand.provider_support import (
    fake_image as fake_image,
)
from tests.components.meiva.sdk.tests.namespaces.understand.provider_support import (
    understand_harness as understand_harness,
)


def test_text_mode_sends_the_material_then_the_prompt_to_the_text_model(
    understand_harness: UnderstandHarness,
) -> None:
    [out] = understand_harness.understand([{"prompt": "summarize", "text": "the quick brown fox"}])

    assert out == "fake answer"
    assert understand_harness.pdf.requests == []
    assert understand_harness.content_of(understand_harness.text) == [
        {"type": "text", "text": "the quick brown fox"},
        {"type": "text", "text": "summarize"},
    ]


def test_effort_invalid_value_raises(understand_harness: UnderstandHarness) -> None:
    with pytest.raises(ValueError, match="effort"):
        understand_harness.understand([{"prompt": "x", "text": "y"}], effort="ultra")
    with pytest.raises(ValueError, match="effort"):
        understand_harness.understand([{"prompt": "x", "text": "y"}], effort="minimal")
    with pytest.raises(TypeError, match="effort"):
        understand_harness.understand([{"prompt": "x", "text": "y"}], effort=cast(Any, 3))
    assert understand_harness.text.requests == []


def test_a_relative_path_resolves_against_the_base_directory(
    understand_harness: UnderstandHarness, tmp_path: Path
) -> None:
    base = tmp_path / "workspace"
    base.mkdir()
    (base / "notes.md").write_text("workspace material", encoding="utf-8")
    understand_harness.configure(base_dir=base)

    understand_harness.understand([{"prompt": "p", "paths": ["notes.md"]}])

    assert understand_harness.content_of(understand_harness.text)[0] == {
        "type": "text",
        "text": "workspace material",
    }


def test_a_content_list_answer_is_flattened_to_its_text_blocks(
    understand_harness: UnderstandHarness,
) -> None:
    understand_harness.text.replies = (
        AIMessage(
            content=[
                {"type": "text", "text": "line one"},
                {"type": "thinking", "text": "ignored"},
                {"type": "text", "text": "line two"},
            ]
        ),
    )

    [out] = understand_harness.understand([{"prompt": "prompt", "text": "material"}])

    assert out == "line one\nline two"


def test_an_image_goes_to_the_image_model_as_a_data_uri(
    understand_harness: UnderstandHarness, fake_image: Path
) -> None:
    understand_harness.configure_models(image="claude-sonnet-5")

    [out] = understand_harness.understand([{"prompt": "describe this", "paths": [str(fake_image)]}])

    assert out == "fake answer"
    assert understand_harness.text.requests == []
    assert understand_harness.pdf.requests == []
    assert understand_harness.content_of(understand_harness.image) == [
        image_block(fake_image.read_bytes()),
        {"type": "text", "text": "describe this"},
    ]


def test_a_missing_text_key_surfaces_as_an_understand_error(
    understand_harness: UnderstandHarness,
) -> None:
    understand_harness.scripted_models.refuse(
        understand_harness.deps.models.text, RuntimeError("DEEPSEEK_API_KEY not set")
    )

    with pytest.raises(UnderstandError, match="DEEPSEEK_API_KEY"):
        understand_harness.understand([{"prompt": "x", "text": "some text"}])


def test_oversized_media_is_refused_before_any_model_is_asked(
    understand_harness: UnderstandHarness, tmp_path: Path
) -> None:
    big = tmp_path / "huge.mp4"
    big.write_bytes(b"\x00" * (20 * 1024 * 1024 + 1))

    with pytest.raises(UnderstandError, match=r"huge\.mp4.*file exceeds 20 MiB limit"):
        understand_harness.understand([{"prompt": "x", "paths": [str(big)]}])

    assert understand_harness.video.requests == []


def test_an_empty_media_answer_is_refused(
    understand_harness: UnderstandHarness, fake_image: Path
) -> None:
    understand_harness.image.replies = ("",)

    with pytest.raises(UnderstandError, match="empty response"):
        understand_harness.understand([{"prompt": "x", "paths": [str(fake_image)]}])


def test_a_typed_provider_failure_is_wrapped_keeping_its_cause(
    understand_harness: UnderstandHarness,
) -> None:
    understand_harness.configure(
        retry=dataclasses.replace(understand_harness.deps.retry, attempts=0)
    )
    error = ModelRateLimitError("rate limit")
    understand_harness.text.replies = (error,)

    with pytest.raises(UnderstandError, match="rate limit") as raised:
        understand_harness.understand([{"prompt": "x", "text": "some text"}])

    assert raised.value.__cause__ is error
    assert len(understand_harness.text.requests) == 1


def test_unknown_model_error_preserves_identity_without_retry(
    understand_harness: UnderstandHarness,
) -> None:
    error = RuntimeError("rate limit")
    understand_harness.text.replies = (error,)

    with pytest.raises(type(error)) as raised:
        understand_harness.understand([{"prompt": "x", "text": "some text"}])

    assert raised.value is error
    assert len(understand_harness.text.requests) == 1


def test_paths_missing_file_raises(understand_harness: UnderstandHarness, tmp_path: Path) -> None:
    good = tmp_path / "good.png"
    Image.new("RGB", (2, 2), "white").save(good)

    with pytest.raises(FileNotFoundError, match="does not name an existing file"):
        understand_harness.understand(
            [{"prompt": "p", "paths": [str(good), str(tmp_path / "missing.png")]}]
        )
