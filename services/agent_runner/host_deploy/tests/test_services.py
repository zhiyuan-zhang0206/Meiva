from services.agent_runner.host_deploy.plist import RELEASE_MARKER, affected_services

_ALL = {
    "host",
    "web",
    "browser",
    "browser-mcp",
    "computer-mcp",
    "embeddinggemma",
    "memory-indexer",
    "memory-search",
    "pty-sessions",
}


def test_a_web_only_commit_restarts_only_web_and_ignores_the_release_marker() -> None:
    changed = [RELEASE_MARKER, "ui/web/src/app/page.tsx"]
    assert affected_services(changed, _ALL) == ("web",)


def test_the_release_marker_alone_restarts_nothing() -> None:
    assert affected_services([RELEASE_MARKER], _ALL) == ()


def test_a_pty_sessions_change_restarts_its_sidecar_not_the_host() -> None:
    changed = ["services/agent_runner/pty_sessions/daemon.py"]
    assert affected_services(changed, _ALL) == ("pty-sessions",)


def test_a_host_runtime_change_restarts_the_host_only() -> None:
    changed = ["services/agent_runner/agent_host/invocation/host_runtime/entry.py"]
    assert affected_services(changed, _ALL) == ("host",)


def test_a_base_change_restarts_every_python_service_but_not_web() -> None:
    assert affected_services(["base/clock/timers.py"], _ALL) == (
        "host",
        "browser",
        "browser-mcp",
        "computer-mcp",
        "embeddinggemma",
        "memory-indexer",
        "memory-search",
        "pty-sessions",
    )


def test_only_installed_services_are_considered() -> None:
    assert affected_services(["base/x.py"], {"host", "web"}) == ("host",)


def test_no_previous_release_or_force_restarts_everything_installed() -> None:
    assert affected_services(None, {"host", "web"}) == ("host", "web")
    assert affected_services([], {"host", "web"}, force_restart_all=True) == ("host", "web")


def test_the_node_entry_script_restarts_every_python_service() -> None:
    changed = ["scripts/host_ops/host_deploy/node_entry.py"]
    assert "web" not in affected_services(changed, _ALL)
    assert "host" in affected_services(changed, _ALL)


def test_a_memory_search_change_restarts_only_the_search_sidecar() -> None:
    assert affected_services(["services/derived/memory_search/app.py"], _ALL) == ("memory-search",)


def test_a_memory_indexer_change_restarts_only_the_indexer_sidecar() -> None:
    assert affected_services(["services/derived/memory_indexer/chunking.py"], _ALL) == (
        "memory-indexer",
    )


def test_an_embeddinggemma_change_restarts_the_server_and_its_importers() -> None:
    assert affected_services(["services/derived/embeddinggemma/contract.py"], _ALL) == (
        "embeddinggemma",
        "memory-indexer",
        "memory-search",
    )


def test_the_embedding_provider_modules_restart_the_search_service_too() -> None:
    changed = ["services/derived/memory_indexer/embeddings/factory.py"]
    assert affected_services(changed, _ALL) == ("memory-indexer", "memory-search")
