from __future__ import annotations

import pytest

from base.host.boundary.untyped import object_of
from meiva.sdk_surface import meiva_module, metering
from meiva.support.sdk.tests.sampling_owners import fixed_sampling_owner


def test_a_plugin_load_is_undone_by_the_autouse_teardown(request: pytest.FixtureRequest) -> None:
    import meiva.mcps
    from meiva.sdk_surface import install
    from meiva.sdk_surface.extensions import load_extensions
    from meiva.sdk_surface.installation import installed
    from meiva.sdk_surface.pure.plans.metering.recorder_plan import is_recorder

    assert "_restore_metering" in request.fixturenames

    install.uninstall()
    bare_funnel = meiva.mcps.call_funnel.call_raw

    load_extensions(sampling=fixed_sampling_owner())
    metered = {
        fq
        for p, a, fq in metering.read_surface(meiva_module()).routines
        if is_recorder(object_of(getattr, p, a))
    }
    assert metered, "the leak this guards is gone"
    assert is_recorder(meiva.mcps.call_funnel.call_raw)

    installation = installed()
    assert installation is not None
    metering.uninstall(installation.metered)
    assert meiva.mcps.call_funnel.call_raw is bare_funnel
    assert not [
        fq
        for p, a, fq in metering.read_surface(meiva_module()).routines
        if is_recorder(object_of(getattr, p, a))
    ]
