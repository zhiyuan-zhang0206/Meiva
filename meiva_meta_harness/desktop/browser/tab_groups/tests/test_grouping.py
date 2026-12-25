"""Per-agent tab groups: the CDP client, the extension files and the failure policy.

Grouping is presentation only. A failure to group must leave the page open and
usable and leave a WARNING behind -- never an exception into the browser
operation, never silence (see
docs/decisions/engineering/design/contracts/2026-10-12-presentation-only-failure-degrades-with-warning.md).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import TypeGuard
from uuid import UUID

import pytest
import websockets.asyncio.server
from websockets.asyncio.server import ServerConnection

from base.clock import SYSTEM_TIMERS
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser.tab_groups import grouping
from meiva_meta_harness.desktop.browser.tab_groups.grouping import (
    EXTENSION_DIR,
    EXTENSION_NAME,
    AgentTabGroups,
    ExtensionWorker,
    stage_extension,
    staged_extension_dir,
)

EXTENSION_ID = "ext0123456789abcdefghijklmnopabcd"


type CdpParams = dict[str, object]
type CdpResult = dict[str, object]
type CdpOutcome = CdpResult | Exception
type CdpHandler = CdpOutcome | Callable[[CdpParams], CdpOutcome | Awaitable[CdpOutcome]]
type CdpHandlers = dict[str, CdpHandler]


def _is_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _sock_port(raw_addr: object) -> int:
    assert _is_tuple(raw_addr) and len(raw_addr) >= 2 and isinstance(raw_addr[1], int)
    return raw_addr[1]


# meiva:note
# Recorded CDP websocket state for assertions.
class FakeCdpWS:
    def __init__(self, handlers: CdpHandlers) -> None:
        self.handlers = handlers
        self.sent: list[dict[str, object]] = []

    def methods(self) -> list[str]:
        out: list[str] = []
        for request in self.sent:
            method = request.get("method")
            if isinstance(method, str):
                out.append(method)
        return out


def _page(target_id: str, url: str = "https://example.com/") -> dict[str, str]:
    return {"id": target_id, "type": "page", "url": url}


SHIPPED_WORKER = next(EXTENSION_DIR.glob("group-*.js")).name


class ChromeModel:
    """The extension-relevant state of one Chrome, as CDP handlers.

    ``loaded``: the extension is loaded in this Chrome session (False on a fresh
    or restarted Chrome); ``worker``: the file name of its running service worker
    or None when it idled out. ``loadUnpacked`` loads the extension and starts the
    shipped worker, like Chrome does.
    """

    def __init__(
        self,
        *,
        loaded: bool = False,
        worker: str | None = None,
        script_delay: int = 0,
        ungrouped: bool = True,
        report: CdpResult | None = None,
        converge: list[CdpResult] | None = None,
        converge_error: Exception | None = None,
    ) -> None:
        self.loaded = loaded
        self.worker = worker
        self.script_delay = script_delay  # probes answering "undefined" before the script ran
        self.ungrouped = ungrouped
        # meiva:note
        # What the worker reports for `meivaGroup` (a convergence of one window) and
        # for `meivaConvergeAll` (one report per group it found). A test sets the
        # merge it wants to see reported, or the failure `converge_all` must degrade.
        # meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
        self.report = report or {
            "title": f"Meiva #{agent_uuid(7)}",
            "windowId": 1,
            "groups": [11],
            "kept": 11,
            "merged": 0,
            "moved": 0,
            "created": False,
        }
        self.converge = converge if converge is not None else []
        self.converge_error = converge_error
        self.expressions: list[str] = []
        self.uninstalled: list[str] = []

    def handlers(self) -> CdpHandlers:
        return {
            "Extensions.getExtensions": self._get_extensions,
            "Extensions.loadUnpacked": self._load_unpacked,
            "Extensions.uninstall": self._uninstall,
            "Target.getTargets": self._get_targets,
            "Target.attachToTarget": {"sessionId": "S1"},
            "Runtime.evaluate": self._evaluate,
        }

    def _evaluate(self, params: CdpParams) -> CdpOutcome:
        expression = params["expression"]
        assert isinstance(expression, str)
        self.expressions.append(expression)
        if expression == "typeof meivaGroup":
            if self.script_delay > 0:
                self.script_delay -= 1
                return {"result": {"type": "string", "value": "undefined"}}
            return {"result": {"type": "string", "value": "function"}}
        if expression.startswith("meivaUngroupLast("):
            return {"result": {"type": "boolean", "value": self.ungrouped}}
        if expression == "meivaConvergeAll()":
            if self.converge_error is not None:
                return self.converge_error
            return {"result": {"type": "object", "value": self.converge}}
        return {"result": {"type": "object", "value": self.report}}

    def _get_extensions(self, _params: CdpParams) -> CdpResult:
        found = (
            [{"id": EXTENSION_ID, "name": EXTENSION_NAME, "path": str(EXTENSION_DIR)}]
            if self.loaded
            else []
        )
        return {"extensions": found}

    def _load_unpacked(self, params: CdpParams) -> CdpResult:
        assert params == {"path": str(EXTENSION_DIR)}
        self.loaded, self.worker = True, SHIPPED_WORKER
        return {"id": EXTENSION_ID}

    def _uninstall(self, params: CdpParams) -> CdpResult:
        self.uninstalled.append(str(params["id"]))
        return {}

    def _get_targets(self, _params: CdpParams) -> CdpResult:
        infos = [{"type": "page", "url": "https://example.com/", "targetId": "P1"}]
        if self.worker is not None:
            url = f"chrome-extension://{EXTENSION_ID}/{self.worker}"
            infos.append({"type": "service_worker", "url": url, "targetId": "SW1"})
        return {"targetInfos": infos}


def _chrome_handlers() -> CdpHandlers:
    return ChromeModel().handlers()


# meiva:note
# Loopback HTTP + websocket surfaces of one Chrome.
class FakeChrome:
    def __init__(
        self,
        handlers: CdpHandlers,
        *,
        wedged_http: bool = False,
        wedged_ws: bool = False,
        racy_groups: list[str] | None = None,
    ) -> None:
        self.listings: list[object] = []
        self.ws = FakeCdpWS(handlers)
        self.http_urls: list[str] = []
        self.port: int = 0
        self.ws_port: int = 0
        self.wedged_http = wedged_http
        self.wedged_ws = wedged_ws
        self.racy_groups = racy_groups
        self.ws_entered = asyncio.Event()
        self._unwedge = asyncio.Event()
        self._http_server: asyncio.Server | None = None
        self._ws_server: websockets.asyncio.server.Server | None = None

    @classmethod
    async def start(
        cls,
        handlers: CdpHandlers,
        *,
        wedged_http: bool = False,
        wedged_ws: bool = False,
        racy_groups: list[str] | None = None,
    ) -> FakeChrome:
        chrome = cls(
            handlers,
            wedged_http=wedged_http,
            wedged_ws=wedged_ws,
            racy_groups=racy_groups,
        )
        ws_server = await websockets.asyncio.server.serve(chrome._handle_ws, "127.0.0.1", 0)
        chrome._ws_server = ws_server
        ws_sock = next(iter(ws_server.sockets))
        chrome.ws_port = _sock_port(object_of(ws_sock.getsockname))
        http_server = await asyncio.start_server(chrome._handle_http, "127.0.0.1", 0)
        chrome._http_server = http_server
        http_sock = next(iter(http_server.sockets or ()))
        chrome.port = _sock_port(object_of(http_sock.getsockname))
        _CLEANUPS.append(chrome)
        return chrome

    async def close(self) -> None:
        self._unwedge.set()
        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
        if self._http_server is not None:
            self._http_server.close()
            await self._http_server.wait_closed()

    def groups(
        self,
        *,
        listing_timeout_s: float = grouping.LISTING_TIMEOUT_S,
        group_timeout_s: float = grouping.GROUP_TIMEOUT_S,
        worker_wait_s: float = grouping.WORKER_WAIT_S,
        extension_dir: Path = EXTENSION_DIR,
    ) -> AgentTabGroups:
        return AgentTabGroups(
            self.port,
            _TASK_GROUPS[0],
            worker=ExtensionWorker(
                self.port,
                timers=SYSTEM_TIMERS,
                extension_dir=extension_dir,
                worker_wait_s=worker_wait_s,
            ),
            listing_timeout_s=listing_timeout_s,
            group_timeout_s=group_timeout_s,
        )

    async def _handle_http(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            first_line = raw.decode("latin-1").splitlines()[0]
            path = first_line.split(" ")[1]
            self.http_urls.append(f"http://127.0.0.1:{self.port}{path}")
            if self.wedged_http:
                await self._unwedge.wait()
                return
            if path.endswith("/json/version"):
                payload: object = {
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.ws_port}/devtools/browser"
                }
            else:
                outcome = self.listings.pop(0)
                if isinstance(outcome, Exception):
                    return
                payload = outcome
            body = json.dumps(payload).encode("utf-8")
            header = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1")
            writer.write(header + body)
            await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def _racy_group_state(self, method: str, params: dict[str, object]) -> tuple[str, bool | None]:
        if self.racy_groups is None or method != "Runtime.evaluate":
            return "", None
        expression = params.get("expression")
        if not isinstance(expression, str):
            return "", None
        match = re.fullmatch(r'meivaGroup\("[^"]+", "([^"]+)"\)', expression)
        if not match:
            return "", None
        title = match.group(1)
        return title, title in self.racy_groups

    async def _ws_reply(
        self, request: dict[str, object]
    ) -> tuple[dict[str, object], str, bool | None]:
        raw_params = request.get("params")
        params = raw_params if is_object_dict(raw_params) else {}
        method = request["method"]
        assert isinstance(method, str)
        title, exists = self._racy_group_state(method, params)
        handler = self.ws.handlers[method]
        outcome = handler(params) if callable(handler) else handler
        if isinstance(outcome, Awaitable):
            outcome = await outcome
        reply: dict[str, object] = {"id": request["id"]}
        if isinstance(outcome, Exception):
            reply["error"] = {"code": -32000, "message": str(outcome)}
        else:
            reply["result"] = outcome
        return reply, title, exists

    async def _handle_ws(self, conn: ServerConnection) -> None:
        self.ws_entered.set()
        if self.wedged_ws:
            await self._unwedge.wait()
            return
        with suppress(websockets.ConnectionClosed):
            async for raw_msg in conn:
                data = raw_msg if isinstance(raw_msg, str) else raw_msg.decode("utf-8")
                request = object_of(json.loads, data)
                assert is_object_dict(request)
                self.ws.sent.append(request)
                reply, title, exists = await self._ws_reply(request)
                await conn.send(json.dumps({"method": "Target.targetInfoChanged", "params": {}}))
                if exists is not None and self.racy_groups is not None:
                    await asyncio.sleep(0.02)
                    if not exists:
                        self.racy_groups.append(title)
                await conn.send(json.dumps(reply))


_TASK_GROUPS: list[asyncio.TaskGroup] = []
_CLEANUPS: list[FakeChrome] = []


@pytest.fixture(autouse=True)
async def _daemon_task_group() -> AsyncIterator[None]:
    """The daemon's root TaskGroup, which owns the background grouping tasks."""
    try:
        async with asyncio.TaskGroup() as tg:
            _TASK_GROUPS.append(tg)
            yield
    finally:
        _TASK_GROUPS.clear()
        while _CLEANUPS:
            await _CLEANUPS.pop().close()


async def _group(
    groups: AgentTabGroups,
    agent_id: UUID,
    before: frozenset[str] | None,
) -> None:
    """`group_new_page`, then wait for the background grouping it started."""
    await groups.group_new_page(agent_id, before)
    await asyncio.gather(*groups._filing.values())


def _warnings(records: LogRecords) -> list[str]:
    return records.messages("WARNING")


# ── The group title ──────────────────────────────────────────────────────────


# ── The extension that ships with the package ───────────────────────────────


def test_worker_filename_carries_its_content_hash() -> None:
    """Chrome caches an extension's service-worker script in the profile and keeps
    running the cached copy when only the content changes (measured on Chrome 153;
    a bumped manifest version does not help). Only a new FILE NAME reliably
    loads new code, so the name must follow the content."""
    workers = sorted(EXTENSION_DIR.glob("group-*.js"))
    assert len(workers) == 1
    digest = hashlib.sha256(workers[0].read_bytes()).hexdigest()[:12]
    assert workers[0].name == f"group-{digest}.js", (
        f"worker content changed: rename it to group-{digest}.js and update "
        "extension/manifest.json background.service_worker"
    )


def test_staged_extension_dir_syncs_manifest_and_prunes_stale_workers(tmp_path: Path) -> None:
    staged = staged_extension_dir(tmp_path)
    staged.mkdir(parents=True)
    (staged / "group-000000000000.js").write_text("// old\n", encoding="utf-8")
    stage_extension(staged)
    assert sorted(p.name for p in staged.iterdir()) == sorted(["manifest.json", SHIPPED_WORKER])
    assert (staged / "manifest.json").read_bytes() == (EXTENSION_DIR / "manifest.json").read_bytes()
    assert (staged / SHIPPED_WORKER).read_bytes() == (EXTENSION_DIR / SHIPPED_WORKER).read_bytes()


def test_worker_is_stateless_and_only_ever_ungroups_an_agents_last_tab() -> None:
    # meiva:note
    # The group is found by title (no groupId survives anywhere), Chrome picks the
    # color, and the worker's one write that can destroy a group is
    # `meivaUngroupLast`: it must check that the group is an agent's (a `Meiva #<id>`
    # title, whichever agent -- the tab is being closed either
    # way) AND that the group has no other member, so a group the user made is never touched. There
    # is still no delete and no storage.
    # meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
    source = next(EXTENSION_DIR.glob("group-*.js")).read_text()
    assert not re.search(r"\bcolor\s*:", source)
    assert not re.search(r"tabs\.remove|tabGroups\.remove|storage\.", source)
    assert "self.meivaUngroupLast" in source
    assert "meivaAgentTitle(group.title) === null" in source
    assert "members.length !== 1" in source
    # meiva:note
    # The ungroup is the last thing the function does, and nothing else calls it.
    # meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
    assert source.count("tabs.ungroup") == 1


# ── snapshot: which page targets exist right now ───────────────────────────


async def test_snapshot_lists_page_targets_only() -> None:
    chrome = await FakeChrome.start({})
    chrome.listings.append(
        [
            _page("T1"),
            {"id": "W1", "type": "service_worker", "url": "chrome-extension://x/sw.js"},
            {"id": "X1", "type": "other", "url": "devtools://devtools/"},
            _page("T2"),
        ]
    )
    assert await chrome.groups().snapshot() == frozenset({"T1", "T2"})
    assert chrome.http_urls == [f"http://127.0.0.1:{chrome.port}/json/list"]


async def test_snapshot_failure_warns_and_returns_none(
    loguru_records: LogRecords,
) -> None:
    chrome = await FakeChrome.start({})
    chrome.listings.append(OSError("connection refused"))
    assert await chrome.groups().snapshot() is None
    messages = _warnings(loguru_records)
    assert len(messages) == 1 and "tab group" in messages[0]


# meiva:note
# group_new_page: the CDP conversation


async def test_group_new_page_files_the_new_target_into_the_agent_group(
    loguru_records: LogRecords,
) -> None:
    chrome = await FakeChrome.start(_chrome_handlers())
    chrome.listings.append([_page("T1"), _page("T2")])

    await _group(chrome.groups(), agent_uuid(7), frozenset({"T1"}))

    ws = chrome.ws
    assert ws.methods() == [
        "Extensions.getExtensions",
        "Extensions.loadUnpacked",
        "Target.getTargets",
        "Target.attachToTarget",
        "Runtime.evaluate",  # waits for the worker script to define meivaGroup
        "Runtime.evaluate",
    ]
    assert ws.sent[1]["params"] == {"path": str(EXTENSION_DIR)}
    assert ws.sent[3]["params"] == {"targetId": "SW1", "flatten": True}
    evaluate = ws.sent[5]
    assert evaluate["sessionId"] == "S1"
    assert evaluate["params"] == {
        "expression": f'meivaGroup("T2", "Meiva #{agent_uuid(7)}")',
        "awaitPromise": True,
        "returnByValue": True,
    }
    assert _warnings(loguru_records) == []


async def test_a_live_worker_is_used_without_reloading_the_extension() -> None:
    """Reloading tears the running worker down; a call that attached to the dying
    target never gets its reply (measured). A live worker is therefore left alone."""
    model = ChromeModel(loaded=True, worker=SHIPPED_WORKER)
    chrome = await FakeChrome.start(model.handlers())
    chrome.listings.append([_page("T1"), _page("T2")])
    await _group(chrome.groups(), agent_uuid(7), frozenset({"T1"}))
    assert "Extensions.loadUnpacked" not in chrome.ws.methods()
    assert chrome.ws.methods()[-1] == "Runtime.evaluate"


@pytest.mark.parametrize(
    ("model", "why"),
    [
        pytest.param(ChromeModel(), "fresh or restarted Chrome: not loaded", id="not-loaded"),
        pytest.param(
            ChromeModel(loaded=True, worker=None),
            "the worker idled out (~30s after its last event)",
            id="worker-idle",
        ),
        pytest.param(
            ChromeModel(loaded=True, worker="group-0000000000aa.js"),
            "an older worker file still runs (Chrome caches the worker script)",
            id="stale-worker-file",
        ),
    ],
)
async def test_extension_is_loaded_again_when_it_is_not_serving(
    model: ChromeModel, why: str
) -> None:
    chrome = await FakeChrome.start(model.handlers())
    chrome.listings.append([_page("T1"), _page("T2")])
    await _group(chrome.groups(), agent_uuid(7), frozenset({"T1"}))
    assert chrome.ws.methods().count("Extensions.loadUnpacked") == 1, why
    assert chrome.ws.methods()[-1] == "Runtime.evaluate"
    assert model.worker == SHIPPED_WORKER


async def test_stale_tab_group_extensions_from_other_paths_are_uninstalled(
    tmp_path: Path,
) -> None:
    staged = staged_extension_dir(tmp_path)
    model = ChromeModel(loaded=False)
    handlers = model.handlers()
    handlers["Extensions.getExtensions"] = {
        "extensions": [
            {"id": "OLD1", "name": EXTENSION_NAME, "path": "/releases/v1/extension"},
            {"id": "OLD2", "name": EXTENSION_NAME, "path": "/releases/v2/extension"},
            {"id": "USER1", "name": "User Dev Extension", "path": "/users/dev/ext"},
        ]
    }

    def load_staged(params: CdpParams) -> CdpResult:
        assert params == {"path": str(staged)}
        model.loaded, model.worker = True, SHIPPED_WORKER
        return {"id": EXTENSION_ID}

    handlers["Extensions.loadUnpacked"] = load_staged
    chrome = await FakeChrome.start(handlers)
    chrome.listings.append([_page("T1"), _page("T2")])

    await _group(chrome.groups(extension_dir=staged), agent_uuid(7), frozenset({"T1"}))

    assert model.uninstalled == ["OLD1", "OLD2"]
    assert (staged / SHIPPED_WORKER).is_file()


# meiva:note
# Failure policy: warn, never raise, never guess


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        pytest.param([_page("T1")], "0 new page targets", id="no-new-target"),
        pytest.param([_page("T1"), _page("T2"), _page("T3")], "2 new page targets", id="two"),
    ],
)
async def test_ambiguous_diff_warns_and_groups_nothing(
    after: list[dict[str, str]],
    expected: str,
    loguru_records: LogRecords,
) -> None:
    chrome = await FakeChrome.start(_chrome_handlers())
    chrome.listings.append(after)
    await _group(chrome.groups(), agent_uuid(7), frozenset({"T1"}))
    assert chrome.ws.sent == []  # never guesses which tab is the agent's
    messages = _warnings(loguru_records)
    assert len(messages) == 1
    assert expected in messages[0] and f"agent {agent_uuid(7)}" in messages[0]


def _evaluate_throws(params: CdpParams) -> CdpResult:
    if params["expression"] == "typeof meivaGroup":
        return {"result": {"type": "string", "value": "function"}}
    return {
        "result": {"type": "object"},
        "exceptionDetails": {"exception": {"description": "Error: no tab for target T2"}},
    }


@pytest.mark.parametrize(
    ("override", "needle"),
    [
        pytest.param(
            {"Extensions.loadUnpacked": RuntimeError("load refused")},
            "load refused",
            id="extension-load-fails",
        ),
        pytest.param(
            {"Target.getTargets": {"targetInfos": []}},
            "service worker target not found",
            id="worker-target-missing",
        ),
        pytest.param(
            {"Runtime.evaluate": _evaluate_throws},
            "no tab for target T2",
            id="worker-throws",
        ),
        pytest.param(
            {"Target.attachToTarget": RuntimeError("attach denied")},
            "attach denied",
            id="attach-fails",
        ),
    ],
)
async def test_cdp_failure_warns_with_cause_and_never_raises(
    override: CdpHandlers,
    needle: str,
    loguru_records: LogRecords,
) -> None:
    handlers = {**_chrome_handlers(), **override}
    chrome = await FakeChrome.start(handlers)
    chrome.listings.append([_page("T1"), _page("T2")])

    await _group(
        chrome.groups(worker_wait_s=0.0), agent_uuid(7), frozenset({"T1"})
    )  # must not raise

    messages = _warnings(loguru_records)
    assert len(messages) == 1
    assert needle in messages[0] and f"Meiva #{agent_uuid(7)}" in messages[0]
    assert "still open" in messages[0]  # tells the reader the page itself is fine


async def test_a_wedged_chrome_is_bounded(
    loguru_records: LogRecords,
) -> None:
    chrome = await FakeChrome.start({}, wedged_http=True)
    groups = chrome.groups(listing_timeout_s=0.05)
    assert await groups.snapshot() is None
    await _group(groups, agent_uuid(7), frozenset())
    assert len(_warnings(loguru_records)) == 2


# meiva:note
# Off the daemon's lock: the page creation never waits for the grouping


async def test_group_new_page_returns_before_the_grouping_runs(
    loguru_records: LogRecords,
) -> None:
    """The caller holds the daemon's serial lock: it gets control back after the one
    target listing, and the grouping (load, attach, call) happens afterwards."""
    chrome = await FakeChrome.start(_chrome_handlers())
    chrome.listings.append([_page("T1"), _page("T2")])
    groups = chrome.groups()

    await groups.group_new_page(agent_uuid(7), frozenset({"T1"}))

    assert chrome.ws.sent == []  # nothing but the listing has happened yet
    assert len(groups._filing) == 1
    await asyncio.gather(*groups._filing.values())
    assert chrome.ws.methods()[-1] == "Runtime.evaluate"
    assert groups._filing == {}
    assert _warnings(loguru_records) == []


async def test_back_to_back_pages_of_one_agent_make_one_group() -> None:
    """Two groupings of one agent in flight at once would each find no group by title
    and each create it. The groupings run one at a time (their own lock)."""
    created: list[str] = []
    model = ChromeModel(loaded=True, worker=SHIPPED_WORKER)
    chrome = await FakeChrome.start(model.handlers(), racy_groups=created)
    chrome.listings.extend(
        [
            [_page("T1"), _page("T2")],
            [_page("T1"), _page("T2"), _page("T3")],
        ]
    )
    groups = chrome.groups()

    await groups.group_new_page(agent_uuid(7), frozenset({"T1"}))
    await groups.group_new_page(agent_uuid(7), frozenset({"T1", "T2"}))
    assert len(groups._filing) == 2  # both in flight together
    await asyncio.gather(*groups._filing.values())

    assert created == [f"Meiva #{agent_uuid(7)}"]
