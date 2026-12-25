# meiva:note
# One-shot background auto-labeler for newly created, unlabeled top-level agents.
# Fires at most once on the agent's first user message when no birth label or `user_agent_label`
# override row exists, calls DeepSeek Flash over the Anthropic Messages endpoint with thinking
# disabled, validates with `label_rules.judge`, and writes atomically via `user_agent_label` only
# when still unset. No schema migration, no polling daemon, no label-origin state machine.
from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from collections.abc import Callable
from sqlite3 import Connection
from uuid import UUID

import httpx

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    read_label_override,
    write_label,
)

from .label_rules import (
    ANTHROPIC_VERSION,
    DEFAULT_AUTO_LABEL_MAX_CHARS,
    DEFAULT_AUTO_LABEL_MAX_TOKENS,
    DEFAULT_AUTO_LABEL_MODEL,
    DEFAULT_AUTO_LABEL_PROMPT_MAX_CHARS,
    DEFAULT_AUTO_LABEL_TIMEOUT_S,
    DEFAULT_DEEPSEEK_MESSAGES_URL,
    Empty,
    Rejected,
    build_request_payload,
    judge,
)

_log = logging.getLogger(__name__)

_DEFAULT_MAX_ATTEMPTED = 10_000
_DEFAULT_MAX_CONCURRENCY = 8


def _count_user_messages(conn: Connection) -> int:
    row = object_of(
        conn.execute(
            "SELECT COUNT(*) FROM host_inbox WHERE kind = ?",
            (InboxKind.USER.value,),
        ).fetchone
    )
    match row:
        case (int() as count,):
            return count
        case _:
            raise ValueError("host_inbox user message count query returned malformed row")


class AutoLabelService:
    """Schedules one-shot DeepSeek Flash auto-labeling on an unlabeled agent's first user turn."""

    def __init__(
        self,
        writes: HostLocalWrites,
        *,
        birth_label: Callable[[UUID], str | None],
        is_top_level: Callable[[UUID], bool],
        api_key: str | None,
        model: str = DEFAULT_AUTO_LABEL_MODEL,
        endpoint: str = DEFAULT_DEEPSEEK_MESSAGES_URL,
        max_chars: int = DEFAULT_AUTO_LABEL_MAX_CHARS,
        prompt_max_chars: int = DEFAULT_AUTO_LABEL_PROMPT_MAX_CHARS,
        max_tokens: int = DEFAULT_AUTO_LABEL_MAX_TOKENS,
        timeout_s: float = DEFAULT_AUTO_LABEL_TIMEOUT_S,
        max_attempted: int = _DEFAULT_MAX_ATTEMPTED,
        max_concurrency: int = _DEFAULT_MAX_CONCURRENCY,
        transport: httpx.AsyncBaseTransport | None = None,
        on_labeled: Callable[[UUID], None] | None = None,
    ) -> None:
        if max_attempted < 1:
            raise ValueError(f"max_attempted must be positive, got {max_attempted}")
        if max_concurrency < 1:
            raise ValueError(f"max_concurrency must be positive, got {max_concurrency}")
        self._writes = writes
        self._birth_label = birth_label
        self._is_top_level = is_top_level
        self._api_key = (api_key or "").strip() or None
        self._model = model
        self._endpoint = endpoint
        self._max_chars = max_chars
        self._prompt_max_chars = prompt_max_chars
        self._max_tokens = max_tokens
        self._timeout_s = timeout_s
        self._max_attempted = max_attempted
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._transport = transport
        self._on_labeled = on_labeled
        self._attempted_lock = threading.Lock()
        self._attempted_set: set[UUID] = set()
        self._attempted_order: deque[UUID] = deque()
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    def is_candidate(self, agent: UUID, content: str) -> bool:
        """Fast in-memory pre-check before touching agent.db."""
        if self._closed or not content.strip():
            return False
        with self._attempted_lock:
            if agent in self._attempted_set:
                return False
        if (self._birth_label(agent) or "").strip():
            return False
        return self._is_top_level(agent)

    def _mark_attempted(self, agent: UUID) -> bool:
        """Record `agent` as seen in a bounded ring; return True if newly marked."""
        with self._attempted_lock:
            if agent in self._attempted_set:
                return False
            if len(self._attempted_order) >= self._max_attempted:
                oldest = self._attempted_order.popleft()
                self._attempted_set.discard(oldest)
            self._attempted_order.append(agent)
            self._attempted_set.add(agent)
            return True

    def check_in_conn(self, agent: UUID, conn: Connection, content: str) -> str | None:
        """Durable first-user-message check run right after inserting a user inbox row.

        Returns the truncated prompt when this message should trigger auto-labeling, else None.
        """
        if not self.is_candidate(agent, content):
            return None
        if read_label_override(conn) is not None:
            _ = self._mark_attempted(agent)
            return None
        if _count_user_messages(conn) != 1:
            _ = self._mark_attempted(agent)
            return None
        if not self._mark_attempted(agent):
            return None
        return content.strip()[: self._prompt_max_chars]

    def check_prompt(self, agent: UUID, content: str) -> str | None:
        """Run the durable DB check in a read transaction and return the prompt if eligible."""
        if not self.is_candidate(agent, content):
            return None
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            return self.check_in_conn(agent, conn, content)

    def schedule(self, agent: UUID, prompt: str) -> asyncio.Task[None] | None:
        """Launch the background one-shot label call on the running event loop."""
        if self._closed:
            return None
        if self._api_key is None:
            _log.warning(
                "auto-label skipped for agent %s: DEEPSEEK_API_KEY is not configured",
                agent,
            )
            return None
        api_key = self._api_key
        task = asyncio.get_running_loop().create_task(
            self._run_one(agent, prompt, api_key),
            name=f"auto-label-{agent}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def close(self) -> None:
        """Cancel and await all in-flight auto-label tasks."""
        self._closed = True
        pending = list(self._tasks)
        for task in pending:
            _ = task.cancel()
        if pending:
            _ = await asyncio.gather(*pending, return_exceptions=True)

    async def _run_one(self, agent: UUID, prompt: str, api_key: str) -> None:
        try:
            async with self._semaphore:
                raw_content = await self._request_content(agent, prompt, api_key)
                if raw_content is None:
                    return
                judgment = judge(raw_content, self._max_chars)
                if isinstance(judgment, Empty):
                    _log.warning(
                        "auto-label produced empty text for agent %s (raw=%r)",
                        agent,
                        judgment.raw,
                    )
                    return
                if isinstance(judgment, Rejected):
                    _log.warning(
                        "auto-label rejected for agent %s (%s): %r",
                        agent,
                        judgment.reason,
                        judgment.label,
                    )
                    return
                wrote = await asyncio.to_thread(self._apply_label_cas, agent, judgment.label)
                if wrote:
                    if self._on_labeled is not None:
                        self._on_labeled(agent)
                    _log.info("auto-label written for agent %s: %r", agent, judgment.label)
                else:
                    _log.info("auto-label skipped for agent %s: label already set", agent)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning(
                "auto-label failed for agent %s: %s: %s",
                agent,
                type(exc).__name__,
                exc,
            )

    async def _request_content(self, agent: UUID, prompt: str, api_key: str) -> object | None:
        headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        payload = build_request_payload(
            prompt,
            model=self._model,
            max_chars=self._max_chars,
            max_tokens=self._max_tokens,
        )
        try:
            async with (
                asyncio.timeout(self._timeout_s),
                httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client,
            ):
                response = await client.post(self._endpoint, headers=headers, json=payload)
        except (TimeoutError, httpx.HTTPError) as exc:
            _log.warning(
                "auto-label request failed for agent %s: %s: %s",
                agent,
                type(exc).__name__,
                exc,
            )
            return None
        if not response.is_success:
            _log.warning(
                "auto-label request returned HTTP %d for agent %s",
                response.status_code,
                agent,
            )
            return None
        try:
            body = object_of(response.json)
        except ValueError as exc:
            _log.warning("auto-label returned invalid JSON for agent %s: %s", agent, exc)
            return None
        if not is_object_dict(body):
            _log.warning("auto-label returned non-object JSON body for agent %s", agent)
            return None
        content = body.get("content")
        if not isinstance(content, str) and not is_object_list(content):
            _log.warning(
                "auto-label response missing valid content field for agent %s",
                agent,
            )
            return None
        return content

    def _apply_label_cas(self, agent: UUID, label: str) -> bool:
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            if (self._birth_label(agent) or "").strip():
                return False
            if read_label_override(conn) is not None:
                return False
            _ = write_label(conn, label)
            return True
