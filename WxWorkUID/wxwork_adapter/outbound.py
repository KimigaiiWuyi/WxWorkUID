"""早柚核心下发 MessageSend 转换为企业微信长连接发送调用。"""

from __future__ import annotations

import uuid
import base64
import asyncio
from typing import Protocol
from urllib.parse import urlsplit
from collections.abc import Callable, Awaitable

import httpx
import msgspec

from gsuid_core.logger import logger
from gsuid_core.models import Message, MessageSend, MessageReceive, normalize_node_items
from gsuid_core.message_models import Button

from .context_store import ReplyContext, ReplyContextStore
from ..wxwork_cli.security import (
    UnsafePathError,
    is_blocked_metadata_url,
    validate_safe_host_file,
)
from ..wxwork_config.config import BotSettings
from ..wxwork_cli.concurrency import KeyedSerialQueue, ConcurrencyLimiter
from ..wxwork_protocol.crypto import (
    MAX_MARKDOWN_BYTES,
    MediaDecryptError,
    split_utf8_chunks,
    detect_media_extension,
    prepare_image_for_upload,
)
from ..wxwork_protocol.models import (
    JsonValue,
    MediaType,
    JsonObject,
    WsResponse,
    WsResponseError,
    MediaUploadResult,
    to_json_value,
    build_to_ai_assistant,
)

_LOG_PREFIX = "log_"
_CONTROL_TYPES = frozenset({"excute_delete_message", "excute_ban_user", "excute_kick_user"})
_HTTP_SCHEMES = ("http://", "https://")
_MAX_CARD_BUTTONS = 6


class WeComOutboundTransport(Protocol):
    @property
    def connected(self) -> bool: ...

    async def respond_markdown(
        self,
        req_id: str,
        content: str,
        *,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse: ...

    async def respond_stream(
        self,
        req_id: str,
        stream_id: str,
        content: str,
        *,
        finish: bool = True,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse: ...

    async def respond_media(
        self,
        req_id: str,
        media_type: MediaType,
        media_id: str,
        *,
        title: str = "",
        description: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse: ...

    async def respond_template_card(self, req_id: str, card: JsonObject) -> WsResponse: ...

    async def send_proactive_markdown(
        self,
        chatid: str,
        chat_type: int,
        content: str,
        *,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse: ...

    async def send_proactive_media(
        self,
        chatid: str,
        chat_type: int,
        media_type: MediaType,
        media_id: str,
        *,
        title: str = "",
        description: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse: ...

    async def send_proactive_template_card(
        self,
        chatid: str,
        chat_type: int,
        card: JsonObject,
    ) -> WsResponse: ...

    async def upload_media(
        self,
        media_type: MediaType,
        filename: str,
        data: bytes,
    ) -> MediaUploadResult: ...


class OutboundSender:
    """消费核心下发的二进制 MessageSend 帧，经企业微信长连接发往用户或群聊。"""

    def __init__(
        self,
        *,
        get_ws: Callable[[], WeComOutboundTransport | None],
        push_core: Callable[[MessageReceive], Awaitable[None]],
        contexts: ReplyContextStore,
        settings: BotSettings,
        max_concurrency: int = 16,
    ) -> None:
        self._get_ws = get_ws
        self._push_core = push_core
        self._contexts = contexts
        self._settings = settings
        self._target_queues = KeyedSerialQueue()
        self._limiter = ConcurrencyLimiter(max_concurrency)
        self._tasks: set[asyncio.Task[None]] = set()

    def apply_settings(self, settings: BotSettings, *, max_concurrency: int | None = None) -> None:
        self._settings = settings
        if max_concurrency is not None:
            self._limiter.set_limit(max_concurrency)

    async def __call__(self, payload: bytes) -> None:
        """非阻塞投递：立即挂入按会话并发队列，避免阻塞核心 _Bot._process。"""
        task = asyncio.create_task(self.dispatch(payload), name="WxWorkUID.outbound")
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(f"[WxWorkUID] 出站投递任务异常: {exc}")

    async def flush(self) -> None:
        tasks = list(self._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def dispatch(self, payload: bytes) -> None:
        try:
            send = msgspec.json.decode(payload, type=MessageSend)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            logger.warning(f"[WxWorkUID] 核心下发帧无法解析，已跳过: {exc}")
            return

        content = send.content or []
        if not content:
            if send.echo:
                await self._send_receipt(send, None)
            return

        head = content[0]
        if head.type is not None and head.type.startswith(_LOG_PREFIX):
            self._handle_log(head.type, head.data)
            return

        if len(content) == 1 and head.type in _CONTROL_TYPES:
            await self._handle_control(send, str(head.type))
            return

        if not send.target_id:
            logger.warning("[WxWorkUID] 核心下发消息缺少 target_id，已丢弃")
            if send.echo:
                await self._send_receipt(send, None)
            return

        # 不同会话全并发发送，同一会话内严格按 FIFO 顺序投递。
        target_key = f"{send.target_type or 'group'}:{send.target_id}"
        async with self._target_queues.hold(target_key):
            async with self._limiter.slot():
                sent_ids = await self._deliver(send, content)
        if send.echo:
            receipt_id: str | list[str] | None
            if not sent_ids:
                receipt_id = None
            elif len(sent_ids) == 1:
                receipt_id = sent_ids[0]
            else:
                receipt_id = sent_ids
            await self._send_receipt(send, receipt_id)

    async def _handle_control(self, send: MessageSend, kind: str) -> None:
        logger.warning(f"[WxWorkUID] 企业微信智能机器人长连接暂不支持控制包 {kind}，已跳过")
        if send.echo:
            await self._send_receipt(send, f"__send_error__:企业微信智能机器人不支持 {kind}")

    def _handle_log(self, kind: str, data: object) -> None:
        level = kind[len(_LOG_PREFIX) :].lower()
        text = str(data) if data is not None else ""
        if level == "error":
            logger.error(f"[早柚] {text}")
        elif level == "warning":
            logger.warning(f"[早柚] {text}")
        elif level == "success":
            logger.success(f"[早柚] {text}")
        else:
            logger.info(f"[早柚] {text}")

    async def _deliver(self, send: MessageSend, content: list[Message]) -> list[str]:
        ws = self._get_ws()
        if ws is None or not ws.connected:
            logger.warning(f"[WxWorkUID] 机器人 {self._settings.label} 未连接企业微信，下发消息已跳过")
            return []

        target_type = "direct" if send.target_type == "direct" else "group"
        target_id = str(send.target_id)
        chat_type = 1 if target_type == "direct" else 2
        reply_ctx = self._contexts.lookup(
            msg_id=send.msg_id or "",
            target_type=target_type,
            target_id=target_id,
        )

        flat_items = _flatten_nodes(content)
        sent_ids: list[str] = []
        text_buffer: list[str] = []

        async def flush_text() -> None:
            if not text_buffer:
                return
            merged = "".join(text_buffer).strip()
            text_buffer.clear()
            if not merged:
                return
            for chunk in split_utf8_chunks(merged, MAX_MARKDOWN_BYTES):
                req_id = await self._send_markdown(ws, target_id, chat_type, chunk, reply_ctx)
                if req_id:
                    sent_ids.append(req_id)

        for msg in flat_items:
            kind = msg.type
            data = msg.data
            if kind is None or data is None:
                continue
            if kind in ("text", "markdown"):
                text_buffer.append(str(data))
            elif kind == "at":
                uid = str(data).strip()
                if uid:
                    text_buffer.append("@all " if uid.lower() == "all" else f"<@{uid}> ")
            elif kind in ("reply", "reply_id", "group", "image_size"):
                continue
            elif kind == "image":
                await flush_text()
                req_id = await self._send_image(ws, target_id, chat_type, str(data), reply_ctx)
                if req_id:
                    sent_ids.append(req_id)
            elif kind == "file":
                await flush_text()
                req_id = await self._send_file(ws, target_id, chat_type, str(data), reply_ctx)
                if req_id:
                    sent_ids.append(req_id)
            elif kind == "record":
                await flush_text()
                req_id = await self._send_binary_media(
                    ws, target_id, chat_type, "voice", str(data), "voice.amr", reply_ctx
                )
                if req_id:
                    sent_ids.append(req_id)
            elif kind == "video":
                await flush_text()
                req_id = await self._send_binary_media(
                    ws, target_id, chat_type, "video", str(data), "video.mp4", reply_ctx
                )
                if req_id:
                    sent_ids.append(req_id)
            elif kind == "buttons":
                title_hint = "".join(text_buffer).strip()
                text_buffer.clear()
                req_id = await self._send_buttons_card(ws, target_id, chat_type, data, title_hint, reply_ctx)
                if req_id:
                    sent_ids.append(req_id)
            elif kind == "card":
                await flush_text()
                card = _extract_template_card(data)
                if card is None:
                    logger.warning("[WxWorkUID] 收到非企业微信模板卡片结构，已跳过")
                    continue
                req_id = await self._send_template_card(ws, target_id, chat_type, card, reply_ctx)
                if req_id:
                    sent_ids.append(req_id)
            else:
                logger.warning(f"[WxWorkUID] 暂不支持下发消息段类型: {kind}")

        await flush_text()
        return sent_ids

    async def _send_markdown(
        self,
        ws: WeComOutboundTransport,
        target_id: str,
        chat_type: int,
        content: str,
        reply_ctx: ReplyContext | None,
    ) -> str | None:
        if reply_ctx is not None:
            to_assistant = build_to_ai_assistant("finished") if reply_ctx.ai_assistant_task_id else None
            try:
                if self._settings.stream_enabled:
                    stream_id = f"stream_{uuid.uuid4().hex[:12]}"
                    resp = await ws.respond_stream(
                        reply_ctx.req_id,
                        stream_id,
                        content,
                        finish=True,
                        to_ai_assistant=to_assistant,
                    )
                else:
                    resp = await ws.respond_markdown(
                        reply_ctx.req_id,
                        content,
                        to_ai_assistant=to_assistant,
                    )
                return resp.headers.req_id or reply_ctx.req_id
            except WsResponseError as exc:
                logger.warning(f"[WxWorkUID] 被动回复失败，降级为主动推送: {exc}")
                self._contexts.invalidate_req(reply_ctx.req_id)

        proactive_assistant = (
            build_to_ai_assistant("finished", reply_ctx.ai_assistant_task_id)
            if reply_ctx is not None and reply_ctx.ai_assistant_task_id
            else None
        )
        try:
            resp = await ws.send_proactive_markdown(
                target_id,
                chat_type,
                content,
                to_ai_assistant=proactive_assistant,
            )
            return resp.headers.req_id or None
        except WsResponseError as exc:
            logger.warning(f"[WxWorkUID] 主动推送 Markdown 失败: {exc}")
            return None

    async def _send_image(
        self,
        ws: WeComOutboundTransport,
        target_id: str,
        chat_type: int,
        raw_ref: str,
        reply_ctx: ReplyContext | None,
    ) -> str | None:
        loaded = await _load_media_bytes(raw_ref, default_name="image.png")
        if loaded is None:
            return None
        raw_bytes, filename = loaded
        try:
            prepared = await prepare_image_for_upload(raw_bytes, filename)
        except MediaDecryptError as exc:
            logger.warning(f"[WxWorkUID] 下发图片预处理失败，已跳过: {exc}")
            return None
        return await self._upload_and_send_media(
            ws, target_id, chat_type, "image", prepared.filename, prepared.data, reply_ctx
        )

    async def _send_file(
        self,
        ws: WeComOutboundTransport,
        target_id: str,
        chat_type: int,
        raw_file: str,
        reply_ctx: ReplyContext | None,
    ) -> str | None:
        name, sep, payload = raw_file.partition("|")
        if not sep:
            loaded = await _load_media_bytes(raw_file, default_name="file.bin")
        else:
            ref = payload.strip()
            if not ref:
                return None
            if not ref.startswith(("base64://", "link://", "file://", *_HTTP_SCHEMES)):
                ref = f"base64://{ref}"
            loaded = await _load_media_bytes(ref, default_name=name.strip() or "file.bin")
        if loaded is None:
            return None
        data, filename = loaded
        return await self._upload_and_send_media(ws, target_id, chat_type, "file", filename, data, reply_ctx)

    async def _send_binary_media(
        self,
        ws: WeComOutboundTransport,
        target_id: str,
        chat_type: int,
        media_type: MediaType,
        raw_ref: str,
        default_name: str,
        reply_ctx: ReplyContext | None,
    ) -> str | None:
        loaded = await _load_media_bytes(raw_ref, default_name=default_name)
        if loaded is None:
            return None
        data, filename = loaded
        return await self._upload_and_send_media(ws, target_id, chat_type, media_type, filename, data, reply_ctx)

    async def _upload_and_send_media(
        self,
        ws: WeComOutboundTransport,
        target_id: str,
        chat_type: int,
        media_type: MediaType,
        filename: str,
        data: bytes,
        reply_ctx: ReplyContext | None,
    ) -> str | None:
        try:
            uploaded = await ws.upload_media(media_type, filename, data)
        except WsResponseError as exc:
            logger.warning(f"[WxWorkUID] 上传 {media_type} 临时素材失败: {exc}")
            return None

        if reply_ctx is not None:
            to_assistant = build_to_ai_assistant("finished") if reply_ctx.ai_assistant_task_id else None
            try:
                resp = await ws.respond_media(
                    reply_ctx.req_id,
                    media_type,
                    uploaded.media_id,
                    to_ai_assistant=to_assistant,
                )
                return resp.headers.req_id or reply_ctx.req_id
            except WsResponseError as exc:
                logger.warning(f"[WxWorkUID] 被动回复 {media_type} 失败，降级主动推送: {exc}")
                self._contexts.invalidate_req(reply_ctx.req_id)

        proactive_assistant = (
            build_to_ai_assistant("finished", reply_ctx.ai_assistant_task_id)
            if reply_ctx is not None and reply_ctx.ai_assistant_task_id
            else None
        )
        try:
            resp = await ws.send_proactive_media(
                target_id,
                chat_type,
                media_type,
                uploaded.media_id,
                to_ai_assistant=proactive_assistant,
            )
            return resp.headers.req_id or None
        except WsResponseError as exc:
            logger.warning(f"[WxWorkUID] 主动推送 {media_type} 失败: {exc}")
            return None

    async def _send_buttons_card(
        self,
        ws: WeComOutboundTransport,
        target_id: str,
        chat_type: int,
        raw_buttons: object,
        title_hint: str,
        reply_ctx: ReplyContext | None,
    ) -> str | None:
        buttons = _extract_buttons(raw_buttons)
        if not buttons:
            if title_hint:
                return await self._send_markdown(ws, target_id, chat_type, title_hint, reply_ctx)
            return None

        # 智能助理场景不支持模板卡片（文档 101903），直接退化为 Markdown 选项提示。
        if reply_ctx is not None and reply_ctx.ai_assistant_task_id:
            hints = "\n".join(f"- {label}: `{cmd}`" for label, cmd in buttons)
            body = f"{title_hint}\n\n{hints}" if title_hint else hints
            return await self._send_markdown(ws, target_id, chat_type, body, reply_ctx)

        card_buttons: list[JsonValue] = [
            {"text": label[:18], "style": 1 if idx == 0 else 2, "key": cmd[:128]}
            for idx, (label, cmd) in enumerate(buttons[:_MAX_CARD_BUTTONS])
        ]
        card: JsonObject = {
            "card_type": "button_interaction",
            "main_title": {
                "title": (title_hint[:36] if title_hint else "请选择操作"),
                "desc": title_hint[36:140] if len(title_hint) > 36 else "",
            },
            "button_list": card_buttons,
            "task_id": f"task_{uuid.uuid4().hex[:16]}",
        }
        return await self._send_template_card(ws, target_id, chat_type, card, reply_ctx)

    async def _send_template_card(
        self,
        ws: WeComOutboundTransport,
        target_id: str,
        chat_type: int,
        card: JsonObject,
        reply_ctx: ReplyContext | None,
    ) -> str | None:
        if reply_ctx is not None and not reply_ctx.ai_assistant_task_id:
            try:
                resp = await ws.respond_template_card(reply_ctx.req_id, card)
                return resp.headers.req_id or reply_ctx.req_id
            except WsResponseError as exc:
                logger.warning(f"[WxWorkUID] 被动回复模板卡片失败，降级主动推送: {exc}")
                self._contexts.invalidate_req(reply_ctx.req_id)

        try:
            resp = await ws.send_proactive_template_card(target_id, chat_type, card)
            return resp.headers.req_id or None
        except WsResponseError as exc:
            logger.warning(f"[WxWorkUID] 主动推送模板卡片失败: {exc}")
            return None

    async def _send_receipt(self, send: MessageSend, message_id: str | list[str] | None) -> None:
        direct = send.target_type == "direct"
        target = str(send.target_id or "")
        receipt = MessageReceive(
            bot_id=send.bot_id,
            bot_self_id=send.bot_self_id,
            msg_id="",
            user_type="direct" if direct else "group",
            group_id=None if direct else target,
            user_id=target if direct else "",
            sender={},
            user_pm=6,
            content=[Message("recall_message_id", {"echo": send.echo, "id": message_id})],
        )
        await self._push_core(receipt)


def _flatten_nodes(content: list[Message]) -> list[Message]:
    """展开 node 合并转发段为扁平消息序列，禁止嵌套。"""
    out: list[Message] = []
    for item in content:
        if item.type == "node":
            nested = normalize_node_items(item.data)
            for child in nested:
                if child.type != "node":
                    out.append(child)
        else:
            out.append(item)
    return out


def _extract_buttons(raw: object) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    if isinstance(raw, Button):
        label = raw.text.strip()
        cmd = raw.data.strip() or label
        if label:
            result.append((label, cmd))
        return result
    if isinstance(raw, list):
        for item in raw:
            result.extend(_extract_buttons(item))
        return result
    if isinstance(raw, dict):
        label = str(raw["text"]).strip() if "text" in raw else ""
        cmd = str(raw["data"]).strip() if "data" in raw else label
        if label:
            result.append((label, cmd))
    return result


def _extract_template_card(raw: object) -> JsonObject | None:
    if not isinstance(raw, dict):
        return None
    if "template_card" in raw and isinstance(raw["template_card"], dict):
        inner = raw["template_card"]
        if "card_type" in inner:
            return {str(k): to_json_value(v) for k, v in inner.items()}
    if "card_type" in raw:
        return {str(k): to_json_value(v) for k, v in raw.items()}
    return None


async def _load_media_bytes(raw_ref: str, *, default_name: str) -> tuple[bytes, str] | None:
    """兼容 base64://、link://、http(s):// 与 file:// 四种媒体形态。"""
    ref = raw_ref.strip()
    if not ref:
        return None

    if ref.startswith("base64://"):
        b64_part = ref[len("base64://") :]
        try:
            data = await asyncio.to_thread(base64.b64decode, b64_part)
        except ValueError as exc:
            logger.warning(f"[WxWorkUID] base64 媒体解码失败: {exc}")
            return None
        ext = detect_media_extension(data, default_name.rsplit(".", 1)[-1] if "." in default_name else "bin")
        stem = default_name.rsplit(".", 1)[0] if "." in default_name else default_name
        return data, f"{stem}.{ext}"

    if ref.startswith("link://"):
        ref = ref[len("link://") :]

    if ref.startswith(_HTTP_SCHEMES):
        if is_blocked_metadata_url(ref):
            logger.warning("[WxWorkUID] 拦截云元数据内网媒体 URL 拉取请求")
            return None
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                resp = await client.get(ref)
                resp.raise_for_status()
                data = resp.content
        except httpx.HTTPError as exc:
            logger.warning(f"[WxWorkUID] 下载外链媒体失败: {exc}")
            return None
        url_name = urlsplit(ref).path.rsplit("/", 1)[-1].strip()
        filename = url_name if url_name and "." in url_name else default_name
        return data, filename

    if ref.startswith("file://"):
        local_str = ref[len("file://") :]
        if len(local_str) > 2 and local_str[0] == "/" and local_str[2] == ":":
            local_str = local_str[1:]
        try:
            local_path = await asyncio.to_thread(validate_safe_host_file, local_str)
        except UnsafePathError as exc:
            logger.warning(f"[WxWorkUID] 拦截敏感本地媒体文件外发: {exc}")
            return None
        exists = await asyncio.to_thread(local_path.is_file)
        if not exists:
            logger.warning(f"[WxWorkUID] 本地媒体文件不存在: {local_path}")
            return None
        data = await asyncio.to_thread(local_path.read_bytes)
        return data, local_path.name or default_name

    # 无前缀时尝试按纯 Base64 解码。
    try:
        data = await asyncio.to_thread(base64.b64decode, ref, None, True)
    except ValueError:
        logger.warning(f"[WxWorkUID] 无法识别的媒体引用形态: {ref[:40]}")
        return None
    return data, default_name
