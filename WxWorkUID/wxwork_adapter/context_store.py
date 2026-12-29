"""消息排重缓存、24 小时回复上下文管理与智能助理分片聚合。"""

from __future__ import annotations

import time
import asyncio
from collections import OrderedDict
from dataclasses import field, dataclass

from ..wxwork_protocol.models import MessageCallbackBody

_DEFAULT_DEDUP_SIZE = 4096
_DEFAULT_CONTEXT_SIZE = 2048
_REPLY_TTL_SECONDS = 24 * 3600.0
_ASSISTANT_AGGREGATE_TIMEOUT = 5.0


class MsgDeduplicator:
    """基于 msgid 的有界 LRU 排重器，避免企业微信重复回调。"""

    def __init__(self, max_size: int = _DEFAULT_DEDUP_SIZE) -> None:
        self._max_size = max(64, max_size)
        self._seen: OrderedDict[str, float] = OrderedDict()

    def seen_or_mark(self, msgid: str) -> bool:
        key = msgid.strip()
        if not key:
            return False
        if key in self._seen:
            self._seen.move_to_end(key)
            return True
        self._seen[key] = time.monotonic()
        while len(self._seen) > self._max_size:
            self._seen.popitem(last=False)
        return False


@dataclass(frozen=True)
class ReplyContext:
    req_id: str
    msg_id: str
    chat_id: str
    chat_type: str
    user_id: str
    created_at: float
    ai_assistant_task_id: str = ""

    def is_expired(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return (current - self.created_at) >= _REPLY_TTL_SECONDS


class ReplyContextStore:
    """记录入站 req_id 与会话上下文，使出站回复在 24 小时内复用 aibot_respond_msg。"""

    def __init__(self, max_size: int = _DEFAULT_CONTEXT_SIZE) -> None:
        self._max_size = max(64, max_size)
        self._by_msg_id: OrderedDict[str, ReplyContext] = OrderedDict()
        self._by_session: OrderedDict[tuple[str, str], ReplyContext] = OrderedDict()

    def remember(
        self,
        *,
        req_id: str,
        msg_id: str,
        chat_id: str,
        chat_type: str,
        user_id: str,
        ai_assistant_task_id: str = "",
    ) -> ReplyContext:
        ctx = ReplyContext(
            req_id=req_id,
            msg_id=msg_id,
            chat_id=chat_id,
            chat_type=chat_type,
            user_id=user_id,
            created_at=time.monotonic(),
            ai_assistant_task_id=ai_assistant_task_id,
        )
        if msg_id:
            self._by_msg_id[msg_id] = ctx
            self._by_msg_id.move_to_end(msg_id)
            while len(self._by_msg_id) > self._max_size:
                self._by_msg_id.popitem(last=False)

        target_key = ("direct" if chat_type == "single" else "group", user_id if chat_type == "single" else chat_id)
        if target_key[1]:
            self._by_session[target_key] = ctx
            self._by_session.move_to_end(target_key)
            while len(self._by_session) > self._max_size:
                self._by_session.popitem(last=False)
        return ctx

    def lookup(
        self,
        *,
        msg_id: str,
        target_type: str,
        target_id: str,
    ) -> ReplyContext | None:
        now = time.monotonic()
        if msg_id and msg_id in self._by_msg_id:
            ctx = self._by_msg_id[msg_id]
            if not ctx.is_expired(now):
                return ctx
            del self._by_msg_id[msg_id]

        session_key = (target_type, target_id)
        if session_key in self._by_session:
            ctx = self._by_session[session_key]
            if not ctx.is_expired(now):
                return ctx
            del self._by_session[session_key]
        return None

    def invalidate_req(self, req_id: str) -> None:
        """当 req_id 被服务端拒绝时失效缓存，后续自动降级主动推送。"""
        for key in [k for k, v in self._by_msg_id.items() if v.req_id == req_id]:
            del self._by_msg_id[key]
        for key in [k for k, v in self._by_session.items() if v.req_id == req_id]:
            del self._by_session[key]


@dataclass
class _PendingAssistantBatch:
    total_count: int
    parts: dict[int, tuple[str, MessageCallbackBody]] = field(default_factory=dict)
    timer: asyncio.Task[None] | None = None


class AssistantCallAggregator:
    """按 task_id 聚合智能助理拆分推送的多条消息（文档 101903）。"""

    def __init__(self, timeout: float = _ASSISTANT_AGGREGATE_TIMEOUT) -> None:
        self._timeout = timeout
        self._batches: dict[str, _PendingAssistantBatch] = {}

    def push(
        self,
        req_id: str,
        body: MessageCallbackBody,
        on_timeout_flush: asyncio.Queue[list[tuple[str, MessageCallbackBody]]],
    ) -> list[tuple[str, MessageCallbackBody]] | None:
        compat = body.compat_info
        if compat is None or compat.source != "ai_assistant" or compat.from_ai_assistant is None:
            return [(req_id, body)]

        meta = compat.from_ai_assistant
        if not meta.task_id or meta.total_sub_count <= 1:
            return [(req_id, body)]

        sub_id = meta.sub_id if meta.sub_id > 0 else 1
        if meta.task_id not in self._batches:
            batch = _PendingAssistantBatch(total_count=meta.total_sub_count)
            self._batches[meta.task_id] = batch
            batch.timer = asyncio.create_task(self._flush_after(meta.task_id, on_timeout_flush))
        else:
            batch = self._batches[meta.task_id]

        batch.parts[sub_id] = (req_id, body)
        if len(batch.parts) >= batch.total_count:
            return self._pop_sorted(meta.task_id)
        return None

    def clear(self) -> None:
        for batch in self._batches.values():
            if batch.timer is not None and not batch.timer.done():
                batch.timer.cancel()
        self._batches.clear()

    def _pop_sorted(self, task_id: str) -> list[tuple[str, MessageCallbackBody]]:
        batch = self._batches.pop(task_id)
        if batch.timer is not None and not batch.timer.done():
            batch.timer.cancel()
        return [batch.parts[idx] for idx in sorted(batch.parts)]

    async def _flush_after(
        self,
        task_id: str,
        queue: asyncio.Queue[list[tuple[str, MessageCallbackBody]]],
    ) -> None:
        try:
            await asyncio.sleep(self._timeout)
        except asyncio.CancelledError:
            return
        if task_id in self._batches:
            items = self._pop_sorted(task_id)
            if items:
                await queue.put(items)
