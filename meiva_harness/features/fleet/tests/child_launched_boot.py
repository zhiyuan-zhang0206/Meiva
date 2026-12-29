def launched_imports_share_boot() -> None:
    import importlib
    import inspect
    import os

    os.environ["MEIVA_AGENT_ID"] = "01900000-0000-7000-8000-000000007123"
    os.environ["TZ"] = "UTC"
    import meiva
    from meiva.agents import spawn
    from meiva.sdk_surface.context.installation.state import Installation, installed
    from meiva.sdk_surface.context.process.model.clients import ClientSet
    from meiva.sdk_surface.context.process.model.context import MeivaContext

    def _assert_runtime_resources_cold(context: MeivaContext, installation: Installation) -> None:
        assert installation.catalog is None
        assert isinstance(context.clients, ClientSet)
        assert context.clients._made == {}

    # meiva:note
    # This proves the launched SDK retains the clock of its launch environment across later
    # imports. It observes the real environment snapshot, not the number of internal method calls.
    def _assert_captured_timezone(context: MeivaContext, installation: Installation) -> None:
        assert installation.clock is not None
        assert installation.clock.authoritative_timezone == "UTC"
        assert context.require_clock().authoritative_timezone == "UTC"

    context = meiva.context
    installation = installed()
    assert installation is not None
    _assert_captured_timezone(context, installation)
    # meiva:note
    # A new clock read would fail on this zone; subsequent imports must use the original clock.
    # The entry does not rewrite or filter this nonempty invalid sentinel.
    os.environ["TZ"] = "invalid-timezone-after-sdk-boot"
    search = meiva.memory.search

    assert "label" in inspect.signature(spawn).parameters
    assert spawn is meiva.agents.spawn
    assert search is meiva.memory.search
    assert meiva.context is context
    assert installed() is installation
    _assert_captured_timezone(context, installation)
    _assert_runtime_resources_cold(context, installation)
    importlib.reload(meiva)
    assert meiva.context is context
    assert installed() is installation
    assert meiva.agents.spawn is spawn
    _assert_captured_timezone(context, installation)
    os.environ["TZ"] = "UTC"


launched_imports_share_boot()
