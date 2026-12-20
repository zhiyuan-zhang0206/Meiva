# meiva:note
# What the built-in features add to the SDK of an exec child: the `files.*` wraps of meiva_code
# (context-file injection) and meiva_to_user (panel write tracking) and the project-skill root of
# meiva_code. Both are inert outside an exec turn. This module imports only the SDK-side parts of
# those features, never the agent runtime, so a child's boot stays light.
# meiva:link meiva_builtins/features/README.md

from __future__ import annotations

from meiva.sdk_surface.installation import SdkSurface

from .code import surface as code_surface
from .to_user import surface as to_user_surface


def exec_surface() -> SdkSurface:
    code = code_surface.surface()
    to_user = to_user_surface.surface()
    return SdkSurface(
        wraps=(*code.wraps, *to_user.wraps),
        skill_sources=(*code.skill_sources, *to_user.skill_sources),
    )
