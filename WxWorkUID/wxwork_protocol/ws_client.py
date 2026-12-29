"""企业微信智能机器人长连接 WebSocket 客户端。"""

from __future__ import annotations

import uuid
import base64
import asyncio
import hashlib
from collections.abc import Callable, Awaitable

import msgspec
from websockets.exceptions import ConnectionClosed
from websockets.asyncio.client import connect
from websockets.asyncio.connection import Connection

from gsuid_core.logger import logger

from .crypto import MAX_FILE_BYTES, MAX_IMAGE_BYTES, MAX_VIDEO_BYTES, MAX_VOICE_BYTES
from .models import (
    MediaType,
    JsonObject,
    WsResponse,
    InboundFrame,
    WsResponseError,
    EventCallbackBody,
    MediaUploadResult,
    MessageCallbackBody,
    parse_event_body,
    parse_message_body,
)

MessageCallback = Callable[[str, MessageCallbackBody], Awaitable[None]]
EventCallback = Callable[[str, EventCallbackBody], Awaitable[None]]
KickedCallback = Callable[[], Awaitable[None]]
Hook = Callable[[], Awaitable[None]]

_OPEN_TIMEOUT = 15.0
_REQUEST_TIMEOUT = 30.0
_MAX_WS_SIZE = 2**26
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_UPLOAD_CHUNK_CONCURRENCY = 4
_MAX_UPLOAD_CHUNKS = 100
_MAX_MISSED_HEARTBEATS = 2

_MEDIA_SIZE_LIMITS: dict[MediaType, int] = {
    "image": MAX_IMAGE_BYTES,
    "voice": MAX_VOICE_BYTES,
    "video": MAX_VIDEO_BYTES,
    "file": MAX_FILE_BYTES,
}


class WeComWsClient:
    """企业微信智能机器人长连接客户端（订阅、30s 心跳、回调分发、回复、推送与分片上传）。"""

    def __init__(
        self,
        *,
        bot_id: str,
        secret: str,
        ws_url: str,
        heartbeat_interval: int = 30,
    ) -> None:
        self._bot_id = bot_id
        self._secret = secret
        self._ws_url = ws_url
        self._heartbeat_interval = max(5, heartbeat_interval)
        self._conn: Connection | None = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[WsResponse]] = {}
        self._on_message: MessageCallback | None = None
        self._on_event: EventCallback | None = None
        self._on_kicked: KickedCallback | None = None
        self._kicked = False
        self._bg_tasks: set[asyncio.Task[None]] = set()

    def bind(
        self,
        *,
        on_message: MessageCallback,
        on_event: EventCallback,
        on_kicked: KickedCallback | None = None,
    ) -> None:
        self._on_message = on_message
        self._on_event = on_event
        self._on_kicked = on_kicked

    @property
    def connected(self) -> bool:
        return self._conn is not None

    @property
    def was_kicked(self) -> bool:
        return self._kicked

    def new_req_id(self, prefix: str = "wxw") -> str:
        return f"{prefix}_{uuid.uuid4().hex[:16]}"

    async def open(self) -> None:
        self._kicked = False
        self._conn = await connect(
            self._ws_url,
            open_timeout=_OPEN_TIMEOUT,
            ping_interval=None,
            max_size=_MAX_WS_SIZE,
        )

    def adopt(self, conn: Connection) -> None:
        """供测试或外部接管已有连接。"""
        self._kicked = False
        self._conn = conn

    async def serve_connection(self, on_ready: Hook, on_closed: Hook) -> None:
        conn = self._conn
        if conn is None:
            raise RuntimeError("WeComWsClient 尚未建立 WebSocket 连接")

        reader = asyncio.create_task(self._read_loop(conn), name=f"WxWorkUID.read.{self._bot_id}")
        heartbeat: asyncio.Task[None] | None = None
        try:
            await self.subscribe()
            await on_ready()
            heartbeat = asyncio.create_task(
                self._heartbeat_loop(conn),
                name=f"WxWorkUID.ping.{self._bot_id}",
            )
            await reader
        finally:
            if heartbeat is not None and not heartbeat.done():
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if not reader.done():
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            await self._cancel_bg_tasks()
            self._conn = None
            self._fail_pending("WebSocket 连接已关闭")
            await on_closed()

    async def close(self) -> None:
        conn = self._conn
        if conn is not None:
            await conn.close()

    async def request(
        self,
        cmd: str,
        body: JsonObject | None = None,
        *,
        req_id: str | None = None,
        timeout: float = _REQUEST_TIMEOUT,
    ) -> WsResponse:
        conn = self._conn
        if conn is None:
            raise WsResponseError(cmd, -1, "长连接未建立")

        actual_req_id = req_id if req_id else self.new_req_id(cmd)
        payload: JsonObject = {
            "cmd": cmd,
            "headers": {"req_id": actual_req_id},
        }
        if body is not None:
            payload["body"] = body

        future: asyncio.Future[WsResponse] = asyncio.get_running_loop().create_future()
        self._pending[actual_req_id] = future
        raw_text = msgspec.json.encode(payload).decode("utf-8")
        try:
            async with self._write_lock:
                await conn.send(raw_text)
            response = await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as exc:
            raise WsResponseError(cmd, -2, f"等待响应超时（>{timeout:.0f}s）", actual_req_id) from exc
        except (ConnectionClosed, OSError) as exc:
            raise WsResponseError(cmd, -3, f"连接中断: {exc}", actual_req_id) from exc
        finally:
            self._pending.pop(actual_req_id, None)
            if not future.done():
                future.cancel()

        if response.errcode != 0:
            raise WsResponseError(cmd, response.errcode, response.errmsg, actual_req_id)
        return response

    async def subscribe(self) -> WsResponse:
        return await self.request(
            "aibot_subscribe",
            {"bot_id": self._bot_id, "secret": self._secret},
        )

    async def ping(self) -> WsResponse:
        return await self.request("ping", None, timeout=15.0)

    async def respond_welcome_text(self, req_id: str, content: str) -> WsResponse:
        return await self.request(
            "aibot_respond_welcome_msg",
            {"msgtype": "text", "text": {"content": content}},
            req_id=req_id,
        )

    async def respond_welcome_card(self, req_id: str, card: JsonObject) -> WsResponse:
        return await self.request(
            "aibot_respond_welcome_msg",
            {"msgtype": "template_card", "template_card": card},
            req_id=req_id,
        )

    async def respond_markdown(
        self,
        req_id: str,
        content: str,
        *,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        md_body: JsonObject = {"content": content}
        if feedback_id:
            md_body["feedback"] = {"id": feedback_id}
        body: JsonObject = {"msgtype": "markdown", "markdown": md_body}
        if to_ai_assistant is not None:
            body["to_ai_assistant"] = to_ai_assistant
        return await self.request("aibot_respond_msg", body, req_id=req_id)

    async def respond_stream(
        self,
        req_id: str,
        stream_id: str,
        content: str,
        *,
        finish: bool = True,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        stream_body: JsonObject = {
            "id": stream_id,
            "finish": finish,
            "content": content,
        }
        if feedback_id:
            stream_body["feedback"] = {"id": feedback_id}
        body: JsonObject = {"msgtype": "stream", "stream": stream_body}
        if to_ai_assistant is not None:
            body["to_ai_assistant"] = to_ai_assistant
        return await self.request("aibot_respond_msg", body, req_id=req_id)

    async def respond_media(
        self,
        req_id: str,
        media_type: MediaType,
        media_id: str,
        *,
        title: str = "",
        description: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        media_obj: JsonObject = {"media_id": media_id}
        if media_type == "video":
            if title:
                media_obj["title"] = title[:64]
            if description:
                media_obj["description"] = description[:512]
        body: JsonObject = {"msgtype": media_type, media_type: media_obj}
        if to_ai_assistant is not None:
            body["to_ai_assistant"] = to_ai_assistant
        return await self.request("aibot_respond_msg", body, req_id=req_id)

    async def respond_template_card(self, req_id: str, card: JsonObject) -> WsResponse:
        return await self.request(
            "aibot_respond_msg",
            {"msgtype": "template_card", "template_card": card},
            req_id=req_id,
        )

    async def respond_update_card(self, req_id: str, card: JsonObject) -> WsResponse:
        return await self.request(
            "aibot_respond_update_msg",
            {"response_type": "update_template_card", "template_card": card},
            req_id=req_id,
        )

    async def send_proactive_markdown(
        self,
        chatid: str,
        chat_type: int,
        content: str,
        *,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        md_body: JsonObject = {"content": content}
        if feedback_id:
            md_body["feedback"] = {"id": feedback_id}
        body: JsonObject = {
            "chatid": chatid,
            "chat_type": chat_type,
            "msgtype": "markdown",
            "markdown": md_body,
        }
        if to_ai_assistant is not None:
            body["to_ai_assistant"] = to_ai_assistant
        return await self.request("aibot_send_msg", body)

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
    ) -> WsResponse:
        media_obj: JsonObject = {"media_id": media_id}
        if media_type == "video":
            if title:
                media_obj["title"] = title[:64]
            if description:
                media_obj["description"] = description[:512]
        body: JsonObject = {
            "chatid": chatid,
            "chat_type": chat_type,
            "msgtype": media_type,
            media_type: media_obj,
        }
        if to_ai_assistant is not None:
            body["to_ai_assistant"] = to_ai_assistant
        return await self.request("aibot_send_msg", body)

    async def send_proactive_template_card(
        self,
        chatid: str,
        chat_type: int,
        card: JsonObject,
    ) -> WsResponse:
        return await self.request(
            "aibot_send_msg",
            {
                "chatid": chatid,
                "chat_type": chat_type,
                "msgtype": "template_card",
                "template_card": card,
            },
        )

    async def upload_media(
        self,
        media_type: MediaType,
        filename: str,
        data: bytes,
    ) -> MediaUploadResult:
        """执行长连接三步分片上传临时素材（init → chunk → finish）。"""
        total_size = len(data)
        if total_size == 0:
            raise WsResponseError("aibot_upload_media_init", -4, "待上传素材为空")
        limit = _MEDIA_SIZE_LIMITS[media_type]
        if total_size > limit:
            raise WsResponseError(
                "aibot_upload_media_init",
                -5,
                f"素材大小 {total_size} 字节超过 {media_type} 上限 {limit} 字节",
            )

        safe_name = (filename.strip() or f"media.{media_type}")[:256]
        total_chunks = max(1, (total_size + _UPLOAD_CHUNK_BYTES - 1) // _UPLOAD_CHUNK_BYTES)
        if total_chunks > _MAX_UPLOAD_CHUNKS:
            raise WsResponseError(
                "aibot_upload_media_init",
                -6,
                f"分片数 {total_chunks} 超过上限 {_MAX_UPLOAD_CHUNKS}",
            )

        md5_hex, encoded_chunks = await asyncio.to_thread(_prepare_upload_chunks, data)
        init_resp = await self.request(
            "aibot_upload_media_init",
            {
                "type": media_type,
                "filename": safe_name,
                "total_size": total_size,
                "total_chunks": total_chunks,
                "md5": md5_hex,
            },
        )
        if init_resp.body is None or "upload_id" not in init_resp.body:
            raise WsResponseError("aibot_upload_media_init", -7, "初始化上传未返回 upload_id")
        upload_id_val = init_resp.body["upload_id"]
        if not isinstance(upload_id_val, str) or not upload_id_val:
            raise WsResponseError("aibot_upload_media_init", -7, "upload_id 字段类型非法")

        # 文档 101838 支持乱序幂等分片上传，并发发送分片以缩短大文件耗时。
        chunk_sem = asyncio.Semaphore(_UPLOAD_CHUNK_CONCURRENCY)

        async def _send_chunk(idx: int, b64_chunk: str) -> None:
            async with chunk_sem:
                await self.request(
                    "aibot_upload_media_chunk",
                    {
                        "upload_id": upload_id_val,
                        "chunk_index": idx,
                        "base64_data": b64_chunk,
                    },
                )

        await asyncio.gather(*(_send_chunk(idx, b64_chunk) for idx, b64_chunk in enumerate(encoded_chunks)))

        finish_resp = await self.request(
            "aibot_upload_media_finish",
            {"upload_id": upload_id_val},
        )
        if finish_resp.body is None or "media_id" not in finish_resp.body:
            raise WsResponseError("aibot_upload_media_finish", -8, "完成上传未返回 media_id")
        media_id_val = finish_resp.body["media_id"]
        if not isinstance(media_id_val, str) or not media_id_val:
            raise WsResponseError("aibot_upload_media_finish", -8, "media_id 字段类型非法")

        created_at = ""
        if "created_at" in finish_resp.body:
            raw_ts = finish_resp.body["created_at"]
            if isinstance(raw_ts, (str, int)):
                created_at = str(raw_ts)

        resp_type = media_type
        if "type" in finish_resp.body and isinstance(finish_resp.body["type"], str):
            resp_type = finish_resp.body["type"]

        return MediaUploadResult(
            media_type=resp_type,
            media_id=media_id_val,
            created_at=created_at,
        )

    async def _heartbeat_loop(self, conn: Connection) -> None:
        missed = 0
        while self._conn is conn:
            await asyncio.sleep(float(self._heartbeat_interval))
            if self._conn is not conn:
                break
            try:
                await self.ping()
                missed = 0
            except WsResponseError as exc:
                missed += 1
                logger.warning(f"[WxWorkUID] Bot({self._bot_id}) 心跳失败（第 {missed} 次）: {exc}")
                if missed >= _MAX_MISSED_HEARTBEATS:
                    logger.warning(f"[WxWorkUID] Bot({self._bot_id}) 连续心跳超时，主动断开重连")
                    await conn.close()
                    return

    async def _read_loop(self, conn: Connection) -> None:
        async for raw in conn:
            await self._handle_raw_frame(raw)

    async def _handle_raw_frame(self, raw: str | bytes) -> None:
        try:
            frame = msgspec.json.decode(raw, type=InboundFrame)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            logger.warning(f"[WxWorkUID] 收到无法解析的长连接帧，已跳过: {exc}")
            return

        if frame.cmd == "aibot_msg_callback":
            self._spawn_bg(self._dispatch_message(frame), name=f"WxWorkUID.msg.{frame.headers.req_id[:12]}")
            return

        if frame.cmd == "aibot_event_callback":
            self._spawn_bg(self._dispatch_event(frame), name=f"WxWorkUID.evt.{frame.headers.req_id[:12]}")
            return

        req_id = frame.headers.req_id
        if req_id and req_id in self._pending:
            future = self._pending.pop(req_id)
            if not future.done():
                future.set_result(
                    WsResponse(
                        headers=frame.headers,
                        errcode=frame.errcode if frame.errcode is not None else 0,
                        errmsg=frame.errmsg,
                        body=frame.body,
                    )
                )

    async def _dispatch_message(self, frame: InboundFrame) -> None:
        if frame.body is None:
            return
        try:
            body = parse_message_body(frame.body)
        except msgspec.ValidationError as exc:
            logger.warning(f"[WxWorkUID] 消息回调字段异常，已跳过: {exc}")
            return
        if self._on_message is not None:
            await self._on_message(frame.headers.req_id, body)

    async def _dispatch_event(self, frame: InboundFrame) -> None:
        if frame.body is None:
            return
        try:
            body = parse_event_body(frame.body)
        except msgspec.ValidationError as exc:
            logger.warning(f"[WxWorkUID] 事件回调字段异常，已跳过: {exc}")
            return

        if body.event.eventtype == "disconnected_event":
            self._kicked = True
            logger.warning(f"[WxWorkUID] Bot({self._bot_id}) 收到 disconnected_event：已有新连接顶替当前连接")
            if self._on_kicked is not None:
                await self._on_kicked()
            await self.close()
            return

        if self._on_event is not None:
            await self._on_event(frame.headers.req_id, body)

    def _spawn_bg(self, coro: Awaitable[None], *, name: str) -> None:
        async def _wrapped() -> None:
            await coro

        task = asyncio.create_task(_wrapped(), name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_done)

    def _on_bg_done(self, task: asyncio.Task[None]) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(f"[WxWorkUID] 长连接回调任务异常: {exc}")

    async def _cancel_bg_tasks(self) -> None:
        tasks = list(self._bg_tasks)
        self._bg_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _fail_pending(self, reason: str) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_result(WsResponse(errcode=-3, errmsg=reason))


def _prepare_upload_chunks(data: bytes) -> tuple[str, list[str]]:
    md5_hex = hashlib.md5(data).hexdigest()
    chunks = [
        base64.b64encode(data[i : i + _UPLOAD_CHUNK_BYTES]).decode("ascii")
        for i in range(0, len(data), _UPLOAD_CHUNK_BYTES)
    ]
    return md5_hex, chunks
