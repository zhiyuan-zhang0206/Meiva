# meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Iterator

import websockets
from websockets.asyncio.client import ClientConnection

from base.clock import Timers
from base.log import logger
from meiva_meta_harness.desktop.browser.session import (
    ATTACHED,
    CREATED,
    NOTHING,
    browser_ws_url,
    cdp_call,
    cdp_evaluate,
)

AUTO_PIN_PREF = "auto_pin_new_tab_groups"
SETTINGS_URL = "chrome://settings/appearance"

AUTO_PIN_TIMEOUT_S = 10.0
_SETTINGS_POLL_S = 0.1

_SETTINGS_READY = "typeof globalThis.chrome?.settingsPrivate?.getPref"
_READ = f"chrome.settingsPrivate.getPref({json.dumps(AUTO_PIN_PREF)}).then((pref) => pref.value)"
_TURN_OFF = f"chrome.settingsPrivate.setPref({json.dumps(AUTO_PIN_PREF)}, false)"


# meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
async def stop_pinning_new_tab_groups(
    cdp_port: int, *, timers: Timers, timeout_s: float = AUTO_PIN_TIMEOUT_S
) -> None:
    try:
        changed = await asyncio.wait_for(_turn_off(cdp_port, timers), timeout_s)
    except Exception as e:
        logger.opt(exception=not isinstance(e, TimeoutError)).warning(
            "[browser-mcp] could not turn off Chrome's {!r} setting ({}: {}); new tab "
            "groups may still be pinned to the bookmarks bar",
            AUTO_PIN_PREF,
            type(e).__name__,
            e,
        )
        return
    if changed:
        logger.info(
            "[browser-mcp] turned off Chrome's {!r} setting: new tab groups are no longer "
            "pinned to the bookmarks bar",
            AUTO_PIN_PREF,
        )


async def _turn_off(cdp_port: int, timers: Timers) -> bool:
    ids = itertools.count(1)
    async with websockets.connect(await browser_ws_url(cdp_port)) as ws:
        created = await cdp_call(
            ws, ids, "Target.createTarget", {"url": SETTINGS_URL, "background": True}, CREATED
        )
        target_id = created["targetId"]
        try:
            session_id = (
                await cdp_call(
                    ws,
                    ids,
                    "Target.attachToTarget",
                    {"targetId": target_id, "flatten": True},
                    ATTACHED,
                )
            )["sessionId"]
            await _await_settings_api(ws, ids, session_id, timers)
            if await cdp_evaluate(ws, ids, session_id, _READ, await_promise=True) is False:
                return False
            await cdp_evaluate(ws, ids, session_id, _TURN_OFF, await_promise=True)
            after = await cdp_evaluate(ws, ids, session_id, _READ, await_promise=True)
            if after is not False:
                raise RuntimeError(f"the setting still reads {after!r} after turning it off")
            return True
        finally:
            await cdp_call(ws, ids, "Target.closeTarget", {"targetId": target_id}, NOTHING)


async def _await_settings_api(
    ws: ClientConnection, ids: Iterator[int], session_id: str, timers: Timers
) -> None:
    while await cdp_evaluate(ws, ids, session_id, _SETTINGS_READY, await_promise=False) != (
        "function"
    ):
        await timers.asleep(_SETTINGS_POLL_S)
