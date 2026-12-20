from __future__ import annotations

__description__ = (
    "Reminds the agent when its to_user panel (the Markdown file shown to the user "
    "beside its messages) grows past the configured soft word limit"
)

from collections.abc import Callable
from pathlib import Path

from meiva.sdk_surface.installation import SdkSurface, SdkWrap

from .written import record_panel_write


# meiva:link meiva_builtins/features/to_user/docs/panel-write-check.md
def wrapped_write(inner: Callable[..., None], path: str | Path, content: str) -> None:
    result = inner(path, content)
    record_panel_write(path)
    return result


def wrapped_append(inner: Callable[..., None], path: str | Path, content: str) -> None:
    result = inner(path, content)
    record_panel_write(path)
    return result


def wrapped_edit(
    inner: Callable[..., None], path: str | Path, old: str, new: str, *, replace_all: bool = False
) -> None:
    result = inner(path, old, new, replace_all=replace_all)
    record_panel_write(path)
    return result


def surface() -> SdkSurface:
    """What this feature adds to the SDK of an exec child."""
    return SdkSurface(
        wraps=(
            SdkWrap("meiva_to_user", "files.write", wrapped_write),
            SdkWrap("meiva_to_user", "files.append", wrapped_append),
            SdkWrap("meiva_to_user", "files.edit", wrapped_edit),
        ),
    )
