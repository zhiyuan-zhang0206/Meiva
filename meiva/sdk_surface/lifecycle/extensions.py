"""Install a process root's SDK surface into `meiva`.

The framework namespaces are ordinary modules; this module takes the `SdkSurface` a root names
(`installation.py`: the project-context reader and skill-root providers of the built-in features that root runs),
uninstalls the previous load's surface on a replacing load and hands the value to
`meiva.sdk_surface.lifecycle.install`, the one writer of the `meiva` module.
"""

from __future__ import annotations

from typing import Unpack

from meiva.sdk_surface.context.installation.plans.lifecycle_plan import carried_clock
from meiva.sdk_surface.context.installation.state import (
    NO_SURFACE,
    InstallOptions,
    SdkSurface,
    installed,
)
from meiva.sdk_surface.lifecycle import install as sdk_install


# meiva:note
# Install the SDK surface: uninstall the previous round's, then install `surface` over the
# framework namespaces (the one place `meiva` is written: `meiva.sdk_surface.lifecycle.install`). Called at
# host boot, by an exec child and by the agent-side tooling.
#
# Model and configuration consumers receive their composition root's explicit ``catalog``,
# ``provider_keys`` and ``authority``; a load supplies none of them for an inventory-only use, and
# accessing those SDK capabilities then still requires a bound owner. A load that replaces an
# installation carries that installation's clock over unless the caller names its own.
def load_extensions(surface: SdkSurface = NO_SURFACE, **options: Unpack[InstallOptions]) -> None:
    clock = carried_clock(installed(), options.get("clock"))
    sdk_install.uninstall()
    sdk_install.install(
        surface,
        catalog=options.get("catalog"),
        model_endpoint=options.get("model_endpoint"),
        provider_keys=options.get("provider_keys"),
        credentials=options.get("credentials"),
        authority=options.get("authority"),
        clock=clock,
        disabled_entries=options.get("disabled_entries", ()),
    )
