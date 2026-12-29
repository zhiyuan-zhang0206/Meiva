# meiva:note
# `meiva/sdk_surface/operations/attachments/{attach_model,attach_request}.py` unit tests: what a model
# can receive and which members that gates, and the steps of one registration around the read the
# shell makes (the gate and validation, the decision over the file facts). What a leading `~` means is `base.paths.expand`'s, tested beside
# it. Asserted by value over catalogs and facts the test builds; the registration against a real
# file is covered by `tests/components/meiva/sdk/tests/test_attachment_transport.py`.

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from base.lm.attach.constants import ATTACH_MAX_FILE_BYTES, ATTACH_MAX_LABEL_CHARS
from meiva.sdk_surface.operations.attachments.attach_model import (
    media_gated_members,
    modalities_for,
)
from meiva.sdk_surface.operations.attachments.attach_request import (
    FileFacts,
    decide_media,
    prepare_media,
)
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.tests.packages.model_catalog import AddModels
from meiva_harness.lm.tests.packages.model_catalog import add_models as add_models
from meiva_harness.lm.tests.packages.model_catalog import model_catalog as model_catalog

_MEDIA_MODEL = "gpt-5.6-sol"
_TEXT_ONLY_MODEL = "deepseek-v4-pro"
# meiva:note
# The entry point through a permissive view. The arguments the refusal tests pass are exactly the
# ones its annotation refuses, and the point of each test is that the runtime check refuses them too.
_permissive: Callable[..., object] = prepare_media


def _withdrawn_vision_model(
    catalog: ModelCatalog, add_models: AddModels
) -> tuple[str, ModelCatalog]:
    name = "glm-vision-fixture"
    row = replace(
        catalog.models["glm-5.3"],
        spawnable=False,
        unavailable_fallback="glm-5.3",
        media_types=frozenset({"image"}),
    )
    return name, add_models(catalog, {name: row})


def test_a_withdrawn_model_is_judged_as_its_fallback(
    model_catalog: ModelCatalog, add_models: AddModels
) -> None:
    name, catalog = _withdrawn_vision_model(model_catalog, add_models)
    assert modalities_for(name, catalog) == modalities_for("glm-5.3", catalog) == frozenset()


def test_only_a_model_that_cannot_receive_media_hides_attach(model_catalog: ModelCatalog) -> None:
    assert media_gated_members(_TEXT_ONLY_MODEL, catalog=model_catalog) == {"meiva.self.attach"}
    assert media_gated_members(_MEDIA_MODEL, catalog=model_catalog) == frozenset()


def test_a_text_only_model_is_refused_before_the_inputs_are_looked_at(
    model_catalog: ModelCatalog,
) -> None:
    with pytest.raises(RuntimeError, match="text-only"):
        _permissive(3, label=None, catalog=model_catalog, model=_TEXT_ONLY_MODEL, in_turn=True)


def _request(
    model_catalog: ModelCatalog,
    *,
    model: str = _MEDIA_MODEL,
    in_turn: bool = True,
    path: str = "result.png",
    label: str | None = None,
):
    return prepare_media(path, label=label, catalog=model_catalog, model=model, in_turn=in_turn)


def _file(name: str = "result.png", *, size: int = 3, is_file: bool = True) -> FileFacts:
    return FileFacts(resolved=Path("/work") / name, is_file=is_file, size=size)


def test_a_path_that_is_not_a_file_is_not_found(model_catalog: ModelCatalog) -> None:
    with pytest.raises(FileNotFoundError, match="does not name an existing file"):
        decide_media(_request(model_catalog), _file(is_file=False))


def test_a_suffix_the_media_table_does_not_know_is_refused(model_catalog: ModelCatalog) -> None:
    with pytest.raises(ValueError, match="unsupported attachment suffix"):
        decide_media(_request(model_catalog, path="notes.txt"), _file("notes.txt"))


def test_a_modality_the_model_cannot_receive_is_refused(model_catalog: ModelCatalog) -> None:
    with pytest.raises(ValueError, match=r"modality 'video'.*supported modalities: image"):
        decide_media(_request(model_catalog, path="clip.mp4"), _file("clip.mp4"))


def test_a_file_over_the_limit_and_a_label_over_the_limit_are_refused(
    model_catalog: ModelCatalog,
) -> None:
    with pytest.raises(ValueError, match="20 MiB"):
        decide_media(_request(model_catalog), _file(size=ATTACH_MAX_FILE_BYTES + 1))
    long_label = "x" * (ATTACH_MAX_LABEL_CHARS + 1)
    with pytest.raises(ValueError, match="label exceeds"):
        decide_media(_request(model_catalog, label=long_label), _file())
