"""Deterministic in-memory cluster state and workspace fixtures for browser E2E tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from base.api_contracts.idempotency import BROWSER_SEND_PREFIX, USER_SEND_OPERATION_PREFIX

IDLE_AGENT_ID = "0190a000-0000-7000-8000-000000000101"
BUSY_AGENT_ID = "0190a000-0000-7000-8000-000000000102"
FORKED_CHILD_ID = "0190a000-0000-7000-8000-000000000103"
SCHEDULED_CHILD_ID = "0190a000-0000-7000-8000-000000000104"

NODE_ID = "local"
TO_USER_PATH = "to_user.md"
SOURCE_FILE_PATH = "src/app.py"
DASHBOARD_HTML_PATH = "reports/dashboard.html"
MALICIOUS_HTML_PATH = "reports/malicious.html"
SUBDIR_README_PATH = "subdir/readme.md"
CHART_PNG_PATH = "assets/chart.png"
DIAGRAM_SVG_PATH = "assets/diagram.svg"
CHART_PNG_SIZE = (640, 400)
DIAGRAM_SVG_SIZE = (400, 300)
SAMPLE_ATTACHMENT_ID = "00000000-0000-4000-8000-00000000f0a1"
SAMPLE_ATTACHMENT_NAME = "sample-upload.png"
SAMPLE_ATTACHMENT_SIZE = (800, 400)
MEDIA_ANCHOR_TEXT = "Media anchor below images."
HOME_NOTES_DIR = "external_notes"
HOME_GUIDE_PATH = "external_notes/nested/guide.md"

DIAGRAM_SVG = """\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300" width="400" height="300">
  <rect width="400" height="300" rx="12" fill="#f1f5f9" stroke="#334155" stroke-width="4" />
  <rect x="44" y="130" width="56" height="120" rx="6" fill="#2563eb" />
  <rect x="128" y="80" width="56" height="170" rx="6" fill="#0d9488" />
  <rect x="212" y="150" width="56" height="100" rx="6" fill="#ea580c" />
  <rect x="296" y="100" width="56" height="150" rx="6" fill="#475569" />
  <text x="200" y="48" text-anchor="middle" font-family="sans-serif" font-size="22" font-weight="700" fill="#0f172a">SVG 400x300</text>
</svg>
"""


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    body = tag + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Build a valid deterministic RGB PNG image using stdlib zlib/struct."""
    r, g, b = rgb
    border = (234, 88, 12)
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0 (None)
        if y < 6 or y >= height - 6:
            rows.extend(bytes(border) * width)
        else:
            inner_rgb = bytes(
                (
                    min(255, r + (y * 20) // max(1, height)),
                    min(255, g + (y * 15) // max(1, height)),
                    b,
                )
            )
            rows.extend(bytes(border) * 6)
            rows.extend(inner_rgb * max(0, width - 12))
            rows.extend(bytes(border) * min(6, width))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), level=6))
        + _png_chunk(b"IEND", b"")
    )


def sample_attachment_png_bytes() -> bytes:
    """Return deterministic bytes for the mocked inline image attachment."""
    return make_solid_png(SAMPLE_ATTACHMENT_SIZE[0], SAMPLE_ATTACHMENT_SIZE[1], (88, 28, 135))


TO_USER_MARKDOWN = """\
# Release Summary

Deployment checks completed cleanly for the browser regression harness.

- **Status**: Ready for verification
- **Coverage**: Markdown quoting, source line ranges, and sandboxed HTML previews
- [Source file](src/app.py)
- [Subdir with slash](./subdir/)
- [Subdir without slash](./subdir)
- [Home dir](~/external_notes/)
- [Home guide](~/external_notes/nested/guide.md)
"""

SUBDIR_README_MARKDOWN = """\
# Subdir Notes

Directory listing fixture for Workbench regression coverage.
"""

HOME_GUIDE_MARKDOWN = """\
# External Guide

Fixture file stored under the simulated host home directory.
"""

SOURCE_CODE_PYTHON = """\
\"\"\"Sample module for line-ranged code quoting tests.\"\"\"

from __future__ import annotations


def compute_score(values: list[int]) -> int:
    total = sum(values)
    weight = len(values) or 1
    return total // weight


def format_report(name: str, values: list[int]) -> str:
    score = compute_score(values)
    return f"{name}: score={score}"
"""

DASHBOARD_HTML = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Interactive Report</title>
  <style>
    body { font-family: system-ui, sans-serif; padding: 20px; color: #1f2937; }
    button { padding: 6px 12px; cursor: pointer; }
  </style>
</head>
<body>
  <h1 id="report-title">Quarterly Metrics</h1>
  <p id="summary-text">Throughput improved steadily across all benchmark runs.</p>
  <div>
    <button id="counter-btn" type="button">Increment</button>
    <span id="counter-val">0</span>
  </div>
  <script>
    const btn = document.getElementById("counter-btn");
    const val = document.getElementById("counter-val");
    let count = 0;
    btn.addEventListener("click", () => {
      count += 1;
      val.textContent = String(count);
    });
  </script>
</body>
</html>
"""

MALICIOUS_HTML = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Isolation Probe</title>
</head>
<body>
  <pre id="probe-result">pending</pre>
  <iframe
    id="nested-spoof"
    srcdoc="<script>window.top.postMessage({type:'meiva:html-selection',text:'NESTED_SPOOF',rect:{left:10,top:10,right:120,bottom:30,width:110,height:20}},'*');</script>"
  ></iframe>
  <script>
    (async () => {
      const result = {
        origin: window.origin,
        parentBlocked: false,
        cookieBlocked: false,
        fetchBlocked: false,
        nestedSpoofSent: false,
      };
      try {
        void window.parent.document.title;
      } catch (err) {
        result.parentBlocked = err && err.name === "SecurityError";
      }
      try {
        void document.cookie;
      } catch (err) {
        result.cookieBlocked = err && err.name === "SecurityError";
      }
      try {
        await fetch("/api/agents");
      } catch (_err) {
        result.fetchBlocked = true;
      }
      const nested = document.getElementById("nested-spoof");
      result.nestedSpoofSent = Boolean(nested);
      document.getElementById("probe-result").textContent = JSON.stringify(result);
    })();
  </script>
</body>
</html>
"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(value: datetime | None = None) -> str:
    target = _utc_now() if value is None else value.astimezone(UTC)
    return target.strftime("%Y-%m-%dT%H:%M:%SZ")


def write_fixture_workspace(root: Path) -> Path:
    """Populate a deterministic workspace directory for E2E scenarios."""
    root.mkdir(parents=True, exist_ok=True)
    files = {
        TO_USER_PATH: TO_USER_MARKDOWN,
        SOURCE_FILE_PATH: SOURCE_CODE_PYTHON,
        DASHBOARD_HTML_PATH: DASHBOARD_HTML,
        MALICIOUS_HTML_PATH: MALICIOUS_HTML,
        SUBDIR_README_PATH: SUBDIR_README_MARKDOWN,
    }
    for rel_path, body in files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body.encode("utf-8"))
    binary_files = {
        CHART_PNG_PATH: make_solid_png(CHART_PNG_SIZE[0], CHART_PNG_SIZE[1], (30, 64, 175)),
        DIAGRAM_SVG_PATH: DIAGRAM_SVG.encode("utf-8"),
    }
    for rel_path, raw in binary_files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    return root


def write_fixture_home(home: Path) -> Path:
    """Populate a deterministic simulated host home directory outside the workspace."""
    home.mkdir(parents=True, exist_ok=True)
    target = home / HOME_GUIDE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(HOME_GUIDE_MARKDOWN.encode("utf-8"))
    return home


def _roster_agent(
    *,
    agent: str,
    alias: str,
    label: str,
    working: bool,
    fork_source_agent: str | None = None,
) -> dict[str, object]:
    now = _iso_utc()
    return {
        "agent": agent,
        "harness": "codex",
        "node": NODE_ID,
        "capabilities": {
            "stop": working,
            "attachments": True,
            "workspace_files": True,
        },
        "alias": alias,
        "label": label,
        "status": "running" if working else "idling",
        "chat_view": {
            "hidden": False,
            "unread": False,
            "seen_seq": "1",
            "manual_unread_revision": None,
            "has_open_question": False,
        },
        "active_schedules": [],
        "host_model": {"model": "test-model", "reasoning_effort": "medium"},
        "context_usage": {"used_tokens": 1200, "window_tokens": 128000},
        "descendants": [],
        "shells": [],
        "active_shells_count": 0,
        "active_schedules_count": 0,
        "working": working,
        "active": working,
        "liveness": "working" if working else "idle",
        "active_descendants_count": 0,
        "parent": None,
        "kind": "cluster",
        "last_seen_at": now,
        "llm_model": "test-model",
        "reasoning_effort": "medium",
        "spawned_at": now,
        "moving_to": None,
        "nested_under": None,
        "fork_source_agent": fork_source_agent,
    }


def _seed_greeting(agent: str, text: str) -> dict[str, object]:
    now = _iso_utc()
    return {
        "seq": "1",
        "rev": "1",
        "item_id": f"{agent}:msg:1",
        "turn_id": f"turn-{agent[-3:]}-1",
        "parent_item_id": None,
        "kind": "assistant_message",
        "status": "completed",
        "note_type": None,
        "note_harness": None,
        "source": None,
        "show_timestamp": True,
        "payload": text,
        "body_state": "available",
        "created_at": now,
        "started_at": now,
        "ended_at": now,
        "inbox_id": None,
        "meta": {},
    }


def _browser_send_id(operation_key: str) -> str | None:
    if not operation_key.startswith(USER_SEND_OPERATION_PREFIX):
        return None
    suffix = operation_key.removeprefix(USER_SEND_OPERATION_PREFIX)
    parts = suffix.split("-")
    if (
        len(parts) == 5
        and [len(part) for part in parts] == [8, 4, 4, 4, 12]
        and parts[2].startswith("4")
        and parts[3][0] in "89ab"
    ):
        return f"{BROWSER_SEND_PREFIX}{suffix}"
    return None


@dataclass(slots=True)
class MockClusterState:
    """Mutable deterministic state shared between the ASGI proxy and E2E assertions."""

    workspace: Path
    home: Path
    agents: dict[str, dict[str, object]] = field(default_factory=dict)
    timelines: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    revs: dict[str, int] = field(default_factory=dict)
    inbox_seq: int = 0
    balance_refresh_calls: int = 0
    balance_refresh_status: Literal[200, 429] = 200
    fail_questions: bool = False
    media_delay_ms: int = 0
    api_agents_calls: int = 0
    fork_requests: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    inbox_requests: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    roster_subscribers: set[asyncio.Queue[str]] = field(default_factory=set)
    agent_subscribers: dict[str, set[asyncio.Queue[str]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.agents = {
            IDLE_AGENT_ID: _roster_agent(
                agent=IDLE_AGENT_ID,
                alias="101",
                label="Idle Worker",
                working=False,
            ),
            BUSY_AGENT_ID: _roster_agent(
                agent=BUSY_AGENT_ID,
                alias="102",
                label="Busy Worker",
                working=True,
            ),
        }
        self.timelines = {
            IDLE_AGENT_ID: [_seed_greeting(IDLE_AGENT_ID, "Ready for quoting checks.")],
            BUSY_AGENT_ID: [_seed_greeting(BUSY_AGENT_ID, "Currently running a turn.")],
        }
        self.revs = {IDLE_AGENT_ID: 1, BUSY_AGENT_ID: 1}
        self.inbox_seq = 0
        self.balance_refresh_calls = 0
        self.balance_refresh_status = 200
        self.fail_questions = False
        self.media_delay_ms = 0
        self.api_agents_calls = 0
        self.fork_requests.clear()
        self.inbox_requests.clear()

    def seed_media_timeline(self, agent_id: str = IDLE_AGENT_ID) -> str:
        """Append a deterministic message with workspace raster/SVG images and an inline PNG attachment."""
        items = self.timelines.setdefault(agent_id, [])
        seq = str(len(items) + 1)
        rev_num = self.revs.get(agent_id, 0) + 1
        self.revs[agent_id] = rev_num
        rev = str(rev_num)
        now = _iso_utc()
        item_id = f"{agent_id}:msg:media:{rev}"
        png_bytes = sample_attachment_png_bytes()
        item: dict[str, object] = {
            "seq": seq,
            "rev": rev,
            "item_id": item_id,
            "turn_id": f"turn-media-{rev}",
            "parent_item_id": None,
            "kind": "assistant_message",
            "status": "completed",
            "note_type": None,
            "note_harness": None,
            "source": None,
            "show_timestamp": True,
            "payload": (
                "Generated visual fixtures:\n\n"
                f"![Sample chart](./{CHART_PNG_PATH})\n\n"
                f"![Sample diagram](./{DIAGRAM_SVG_PATH})\n\n"
                f"{MEDIA_ANCHOR_TEXT}"
            ),
            "body_state": "available",
            "created_at": now,
            "started_at": now,
            "ended_at": now,
            "inbox_id": None,
            "meta": {
                "markdown_image_dimensions": {
                    f"./{CHART_PNG_PATH}": {
                        "width": CHART_PNG_SIZE[0],
                        "height": CHART_PNG_SIZE[1],
                    },
                    f"./{DIAGRAM_SVG_PATH}": {
                        "width": DIAGRAM_SVG_SIZE[0],
                        "height": DIAGRAM_SVG_SIZE[1],
                    },
                },
                "files": [
                    {
                        "name": SAMPLE_ATTACHMENT_NAME,
                        "size": len(png_bytes),
                        "content_type": "image/png",
                        "url": f"host-attachment:{agent_id}:{SAMPLE_ATTACHMENT_ID}",
                        "width": SAMPLE_ATTACHMENT_SIZE[0],
                        "height": SAMPLE_ATTACHMENT_SIZE[1],
                    }
                ],
            },
        }
        items.append(item)
        return item_id

    def roster_frame(self, *, reset: bool, added: list[dict[str, object]] | None = None) -> str:
        payload = {
            "type": "roster",
            "reset": reset,
            "agents": list(self.agents.values()) if reset else (added or []),
            "removed": [],
            "unavailable_hosts": [],
            "pending_hosts": [],
            "hosts": {NODE_ID: {"seq": self.inbox_seq + len(self.agents), "release": "e2e-test"}},
        }
        return f"data: {json.dumps(payload)}\n\n"

    def run_state_frame(self, agent_id: str) -> str:
        row = self.agents.get(agent_id)
        working = bool(row and row.get("working"))
        payload = {
            "type": "run_state",
            "run_status": "running" if working else "idle",
            "active_turn_id": f"turn-{agent_id[-3:]}-active" if working else None,
            "turn_started_at": _iso_utc() if working else None,
        }
        return f"event: run_state\ndata: {json.dumps(payload)}\n\n"

    def timeline_page(self, agent_id: str) -> dict[str, object]:
        items = self.timelines.get(agent_id, [])
        row = self.agents.get(agent_id)
        working = bool(row and row.get("working"))
        head_seq = items[-1]["seq"] if items else "0"
        head_rev = str(self.revs.get(agent_id, 0))
        return {
            "head_seq": head_seq,
            "head_rev": head_rev,
            "items": items,
            "next_before_seq": None,
            "next_after_seq": None,
            "active_turn_id": f"turn-{agent_id[-3:]}-active" if working else None,
            "run_status": "running" if working else "idle",
            "turn_started_at": _iso_utc() if working else None,
            "server_now": _iso_utc(),
        }

    def record_inbox_message(self, agent_id: str, body: dict[str, object]) -> dict[str, object]:
        self.inbox_requests.append((agent_id, body))
        self.inbox_seq += 1
        items = self.timelines.setdefault(agent_id, [])
        seq = str(len(items) + 1)
        rev_num = self.revs.get(agent_id, 0) + 1
        self.revs[agent_id] = rev_num
        rev = str(rev_num)
        operation_key = str(body.get("operation_key", f"op-{self.inbox_seq}"))
        content = str(body.get("content", ""))
        raw_quote = body.get("quote")
        now = _iso_utc()
        meta: dict[str, object] = {}
        if isinstance(raw_quote, dict):
            meta["quote"] = raw_quote
        send_id = _browser_send_id(operation_key)
        if send_id is not None:
            meta["browser_send_id"] = send_id
        item: dict[str, object] = {
            "seq": seq,
            "rev": rev,
            "item_id": f"{agent_id}:user:{self.inbox_seq}",
            "turn_id": f"turn-user-{self.inbox_seq}",
            "parent_item_id": None,
            "kind": "user_message",
            "status": "completed",
            "note_type": None,
            "note_harness": None,
            "source": None,
            "show_timestamp": True,
            "payload": content,
            "body_state": "available",
            "created_at": now,
            "started_at": now,
            "ended_at": now,
            "inbox_id": self.inbox_seq,
            "meta": meta,
        }
        items.append(item)
        frame = (
            f"event: item_upsert\n"
            f"data: {json.dumps({'type': 'item_upsert', 'rev': rev, 'item': item})}\n\n"
        )
        for queue in list(self.agent_subscribers.get(agent_id, ())):
            queue.put_nowait(frame)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return {
            "agent": agent_id,
            "operation_key": operation_key,
            "digest": digest,
            "inbox_id": self.inbox_seq,
            "inbox_operation_id": f"inbox-op-{self.inbox_seq}",
            "inserted": True,
        }

    def record_fork(self, source_id: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        self.fork_requests.append((source_id, body))
        source = self.agents.get(source_id)
        working = bool(source and source.get("working"))
        raw_label = body.get("label")
        label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else "Forked"
        if working:
            return 202, {
                "agent": SCHEDULED_CHILD_ID,
                "alias": "104",
                "node": NODE_ID,
                "harness": "codex",
                "model": "test-model",
                "reasoning_effort": "medium",
                "label": label,
                "fork_source_agent": source_id,
                "status": "scheduled",
            }
        child = _roster_agent(
            agent=FORKED_CHILD_ID,
            alias="103",
            label=label,
            working=False,
            fork_source_agent=source_id,
        )
        self.agents[FORKED_CHILD_ID] = child
        self.timelines[FORKED_CHILD_ID] = [
            _seed_greeting(FORKED_CHILD_ID, f"Forked session: {label}.")
        ]
        self.revs[FORKED_CHILD_ID] = 1
        frame = self.roster_frame(reset=False, added=[child])
        for queue in list(self.roster_subscribers):
            queue.put_nowait(frame)
        return 201, {
            "agent": FORKED_CHILD_ID,
            "alias": "103",
            "node": NODE_ID,
            "harness": "codex",
            "model": "test-model",
            "reasoning_effort": "medium",
            "label": label,
            "fork_source_agent": source_id,
            "status": "forked",
        }

    def balances_payload(self) -> dict[str, object]:
        now = _utc_now()
        return {
            "observed_at": _iso_utc(now),
            "entries": [
                {
                    "account": "default",
                    "provider": "codex",
                    "node": NODE_ID,
                    "observed_at": _iso_utc(now - timedelta(minutes=2)),
                    "expires_at": _iso_utc(now + timedelta(hours=1)),
                    "windows": [
                        {
                            "group": "default",
                            "name": "primary",
                            "remaining_percent": 72.5,
                            "duration_minutes": 300,
                            "resets_at": _iso_utc(now + timedelta(hours=3)),
                        }
                    ],
                }
            ],
            "unavailable_hosts": [],
        }

    def usage_payload(self, hours: int) -> dict[str, object]:
        now = _utc_now()
        return {
            "unavailable_hosts": [],
            "scope": "live_host_usage",
            "node": NODE_ID,
            "as_of": _iso_utc(now),
            "window_hours": hours,
            "recording_since": _iso_utc(now - timedelta(days=30)),
            "activity": {
                "agents": len(self.agents),
                "started": 5,
                "completed": 4,
                "failed": 0,
            },
            "running": sum(1 for row in self.agents.values() if row.get("working")),
            "tokens": {
                "input": 12000,
                "output": 3000,
                "cache_read": 6000,
                "cache_hit_pct": 50.0,
            },
            "cost_usd": 0.42,
            "subscription_cost_usd": 0.0,
            "openai_cost_usd": 0.42,
            "anthropic_cost_usd": 0.0,
            "google_cost_usd": 0.0,
            "attention": {
                "switches": 3,
                "looks": 4,
                "glances": 1,
                "looks_without_message": 1,
                "focused_seconds": 120.0,
                "mean_look_seconds": 30.0,
                "quiet_seconds": 0.0,
                "messages": 2,
            },
        }
