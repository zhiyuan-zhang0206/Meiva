"""`ClientSet`: clients are built on first use, owned by the set, and released with it."""

from __future__ import annotations

import errno
import os
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.clock.tests.fakes import system_clock
from base.telemetry.delivery.pipeline import EventPipeline


class _Closable:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_nothing_is_built_until_first_use() -> None:
    clients = ClientSet(
        gateway_url="http://gateway.test", gateway=lambda url: httpx.Client(base_url=url)
    )

    assert clients._gateway is None
    assert "not connected" in repr(clients.sql)
    assert "not connected" in repr(clients.redis)
    assert clients.sql is clients.sql  # the proxy is stable; the connection is built on use
    assert clients.gateway.base_url == "http://gateway.test"
    assert clients.gateway is clients.gateway


def test_get_builds_once_per_factory_and_close_releases_what_it_built() -> None:
    clients = ClientSet()
    built: list[_Closable] = []

    def factory() -> _Closable:
        built.append(_Closable())
        return built[-1]

    assert clients.get(factory) is clients.get(factory)
    assert len(built) == 1
    clients.close()
    assert built[0].closed
    assert clients.get(factory) is built[1]  # a closed set builds afresh


def test_explicit_builders_keep_type_keys_and_rebuild_after_close() -> None:
    class ConfiguredClient(_Closable):
        def __init__(self, value: str) -> None:
            super().__init__()
            self.value = value

    inputs = {"first": "one", "second": "two"}
    first = ClientSet(factories={ConfiguredClient: lambda: ConfiguredClient(inputs["first"])})
    second = ClientSet(factories={ConfiguredClient: lambda: ConfiguredClient(inputs["second"])})
    assert not first._made and not second._made
    original = first.get(ConfiguredClient)
    assert original.value == "one"
    assert first.get(ConfiguredClient) is original
    assert second.get(ConfiguredClient).value == "two"
    inputs["first"] = "updated"
    assert first.get(ConfiguredClient) is original
    first.close()
    assert original.closed
    assert first.get(ConfiguredClient) is not original
    assert first.get(ConfiguredClient).value == "updated"
    assert second.get(ConfiguredClient).value == "two"
    first.close()
    second.close()


def test_explicit_builder_failure_is_not_replaced_by_a_default() -> None:
    error = ValueError("invalid supplied configuration")

    def refuses() -> _Closable:
        raise error

    clients = ClientSet(factories={_Closable: refuses})
    with pytest.raises(ValueError) as observed:
        clients.get(_Closable)
    assert observed.value is error
    assert not clients._made


def test_a_wrong_builder_result_is_rejected_and_can_be_retried() -> None:
    valid = _Closable()
    results = iter((object(), valid))
    clients = ClientSet(factories={_Closable: lambda: next(results)})

    with pytest.raises(TypeError, match="builder for _Closable returned object"):
        clients.get(_Closable)

    assert clients.get(_Closable) is valid
    assert clients.get(_Closable) is valid
    clients.close()
    assert valid.closed


@pytest.mark.parametrize("close_fails", [False, True])
def test_a_rejected_builder_result_releases_its_fd(tmp_path: Path, *, close_fails: bool) -> None:
    close_error = OSError("builder close failed")
    with (tmp_path / "builder-resource").open("wb") as handle:
        fd = handle.fileno()

        class WrongClient:
            def close(self) -> None:
                handle.close()
                if close_fails:
                    raise close_error

        clients = ClientSet(factories={_Closable: WrongClient})
        with pytest.raises(
            TypeError, match=r"builder for _Closable returned .*WrongClient"
        ) as error:
            clients.get(_Closable)

        with pytest.raises(OSError) as closed:
            os.fstat(fd)
        assert closed.value.errno == errno.EBADF
        assert error.value.__cause__ is (close_error if close_fails else None)


def test_rejecting_a_builder_alias_preserves_the_cached_client(tmp_path: Path) -> None:
    with (tmp_path / "cached-client").open("wb") as handle:
        fd = handle.fileno()
        close_calls = 0

        class OpenClient:
            def close(self) -> None:
                nonlocal close_calls
                close_calls += 1
                handle.close()

        shared = OpenClient()
        clients = ClientSet(factories={OpenClient: lambda: shared, _Closable: lambda: shared})
        assert clients.get(OpenClient) is shared

        with pytest.raises(TypeError, match=r"builder for _Closable returned .*OpenClient"):
            _ = clients.get(_Closable)

        assert clients.get(OpenClient) is shared
        _ = os.fstat(fd)
        assert close_calls == 0

        clients.close()
        assert close_calls == 1
        with pytest.raises(OSError) as closed:
            _ = os.fstat(fd)
        assert closed.value.errno == errno.EBADF


def test_close_closes_the_connections_it_made_and_keeps_going_past_a_failure() -> None:
    from types import SimpleNamespace
    from typing import cast

    from base.db import Database

    sql, redis = _Closable(), _Closable()

    def connect(*, autocommit: bool) -> _Closable:
        del autocommit
        return sql

    fake_db = cast("Database", SimpleNamespace(connect=connect))
    clients = ClientSet(database=lambda: fake_db, redis=lambda: redis)
    assert clients.sql._get() is sql
    assert clients.redis._get() is redis

    def explode() -> None:
        raise RuntimeError("close failed")

    sql.close = explode  # type: ignore[method-assign]
    clients.close()

    assert redis.closed  # closed despite the SQL close failing


def test_close_releases_the_gateway_client_the_set_built_and_the_next_use_rebuilds() -> None:
    clients = ClientSet(
        gateway_url="http://own.test", gateway=lambda url: httpx.Client(base_url=url)
    )
    own = clients.gateway

    clients.close()
    assert own.is_closed
    rebuilt = clients.gateway
    assert rebuilt is not own
    assert not rebuilt.is_closed
    clients.close()
    assert rebuilt.is_closed


def test_a_derived_gateway_never_reaches_the_owner_it_came_from() -> None:
    parent = ClientSet(
        gateway_url="http://own.test", gateway=lambda url: httpx.Client(base_url=url)
    )
    handed = httpx.Client(base_url="http://derived.test")
    derived = parent.with_gateway(lambda _url: handed)
    seen: dict[str, httpx.Client] = {}
    barrier = threading.Barrier(2)

    def read(name: str, clients: ClientSet) -> None:
        barrier.wait(timeout=5)
        seen[name] = clients.gateway

    threads = [
        threading.Thread(target=read, args=(name, clients))
        for name, clients in (("derived", derived), ("parent", parent))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert seen["derived"] is handed
    assert seen["parent"] is not handed
    assert seen["parent"].base_url.host == "own.test"
    parent.close()
    assert not handed.is_closed
    handed.close()


def test_closing_a_derived_sibling_releases_the_client_its_builder_returned() -> None:
    parent = ClientSet(
        gateway_url="http://own.test", gateway=lambda url: httpx.Client(base_url=url)
    )
    handed = httpx.Client(base_url="http://derived.test")
    derived = parent.with_gateway(lambda _url: handed)

    assert derived.gateway is handed
    derived.close()
    assert handed.is_closed
    assert not parent.gateway.is_closed
    parent.close()


def test_a_client_that_cannot_be_built_raises_at_the_call() -> None:
    def refuses() -> Any:
        raise OSError("no socket")

    with pytest.raises(OSError, match="no socket"):
        ClientSet().get(refuses)


def test_cold_export_observation_and_finalization_build_nothing() -> None:
    def forbidden() -> EventPipeline:
        pytest.fail("a cold ClientSet must not construct an exporter for cleanup or diagnostics")

    clients = ClientSet(pipeline_factory=forbidden)
    assert clients.exports_deferred() is None
    clients.finalize_events()
    clients.close()


def test_description_carries_the_gateway_endpoint_and_no_secret() -> None:
    from base.agents.context.identity import AgentIdentity

    host = MeivaContext(
        identity=AgentIdentity(agent_id=7, owns_loop=True),
        clients=ClientSet(gateway_url="http://gateway.test:8000"),
    )
    description = host.describe()
    assert description["gateway_url"] == "http://gateway.test:8000"
    assert "secret" not in repr(description).lower()

    from base.cluster.machine import MachineFacts

    machine = MachineFacts.of(name="child", role="agent-runner")
    gateway_url = description["gateway_url"]
    assert isinstance(gateway_url, str)
    child = MeivaContext.from_description(
        description,
        clients=ClientSet(gateway_url=gateway_url),
        machine=machine,
        environ={"MEIVA_TEST": "1"},
    )
    assert child.require_machine() is machine
    assert "machine" not in description
    assert child.identity == host.identity
    assert child.clients.gateway_url == "http://gateway.test:8000"


def test_building_a_context_imports_no_connection_stack() -> None:
    """The exec child builds an `MeivaContext` at boot; the clients wait for first use."""
    import subprocess

    proc = subprocess.run(  # noqa: S603 — fixed argv, sys.executable is trusted
        [sys.executable, "-I", str(Path(__file__).with_name("_context_import_child.py"))],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().endswith("[]")


def test_a_built_event_pipeline_is_returned_while_another_thread_builds_a_client() -> None:
    """The log sink's producer must not queue behind a client build that waits on config.

    A thread logging from inside the eager config build is the one the SDK thread's gateway
    build waits for; if the producer needed the set lock it held, both would wait on each other.
    """
    build_started = threading.Event()
    release_build = threading.Event()
    pipeline = EventPipeline(now=system_clock().now, writer=lambda _batch: None)

    def slow_gateway(url: str) -> httpx.Client:
        build_started.set()
        assert release_build.wait(timeout=30)
        return httpx.Client(base_url=url)

    clients = ClientSet(
        gateway_url="http://gateway.test", gateway=slow_gateway, pipeline_factory=lambda: pipeline
    )
    assert clients.event_pipeline() is pipeline
    builder = threading.Thread(target=lambda: clients.gateway)
    builder.start()
    assert build_started.wait(timeout=10)
    returned: list[Any] = []
    reader = threading.Thread(target=lambda: returned.append(clients.event_pipeline()))
    reader.start()
    reader.join(timeout=5)
    blocked = reader.is_alive()
    release_build.set()
    builder.join(timeout=10)
    reader.join(timeout=10)

    pipeline.stop(timeout=2)

    assert not blocked, "event_pipeline() waited for an unrelated client build"
    assert returned == [pipeline]


def test_a_derived_set_keeps_the_event_pipeline_factory_of_its_parent() -> None:
    built: list[EventPipeline] = []

    def pipeline() -> EventPipeline:
        built.append(EventPipeline(now=system_clock().now, writer=lambda _batch: None))
        return built[-1]

    parent = ClientSet(pipeline_factory=pipeline)
    derived = parent.with_gateway(lambda _url: httpx.Client(base_url="http://derived.test"))

    assert derived.event_pipeline() is built[0]
    assert parent.event_pipeline() is built[1]
    for each in built:
        each.stop(timeout=2)


def test_event_producer_answers_the_set_pipeline_only_when_no_process_pipeline_is_bound(
    tmp_path: Path,
) -> None:
    from base import telemetry
    from base.telemetry.delivery.state import process_state

    assert ClientSet().event_producer() is None

    set_pipeline = EventPipeline(now=system_clock().now, writer=lambda _batch: None)
    process_pipeline = EventPipeline(now=system_clock().now, writer=lambda _batch: None)

    def build_set_pipeline() -> EventPipeline:
        return set_pipeline

    clients = ClientSet(pipeline_factory=build_set_pipeline)
    prior_pipeline = process_state["pipeline"]
    try:
        process_state["pipeline"] = None
        producer = clients.event_producer()
        assert producer is not None
        assert producer() is set_pipeline

        telemetry.init_telemetry(home=tmp_path, process="test-clients", pipeline=process_pipeline)
        assert clients.event_producer() is None
    finally:
        process_pipeline.stop(timeout=2)
        set_pipeline.stop(timeout=2)
        process_state["pipeline"] = prior_pipeline
