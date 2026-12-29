"""早柚核心标准 WebSocket 协议桥接模块（主进程与独立子进程双模通用）。"""

from __future__ import annotations

import asyncio
from urllib.parse import quote, urlsplit, urlunsplit
from collections.abc import Callable, Awaitable

import msgspec
from websockets.exceptions import InvalidURI, ConnectionClosed, InvalidHandshake
from websockets.asyncio.client import connect
from websockets.asyncio.connection import Connection

from gsuid_core.config import core_config
from gsuid_core.logger import logger
from gsuid_core.models import MessageReceive

from ..wxwork_cli.security import redact_url_tokens
from ..wxwork_config.config import core_ws_url_override

_OUTBOUND_QUEUE_MAX = 1000
_MAX_WS_SIZE = 2**26
_BACKOFF_STEPS = (0.3, 0.5, 1.0, 2.0, 5.0)
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "all", "none", "dual", "localhost"})


def resolve_core_ws_url(route_bot_id: str, *, override_url: str = "") -> str:
    """解析早柚核心 /ws/{route_bot_id} 连接地址，并按需附加 WS_TOKEN 鉴权参数。"""
    encoded_bot = quote(route_bot_id.strip() or "WxWork", safe="")
    raw_token = core_config.get_config("WS_TOKEN")
    token = str(raw_token).strip() if isinstance(raw_token, str) else ""

    custom = override_url.strip()
    if custom:
        parsed = urlsplit(custom)
        scheme = parsed.scheme or "ws"
        netloc = parsed.netloc
        path = parsed.path.rstrip("/")
        if "{bot_id}" in path:
            path = path.replace("{bot_id}", encoded_bot)
        elif not path or path == "/ws":
            path = f"/ws/{encoded_bot}"
        query = parsed.query
        if token and "token=" not in query:
            query = f"{query}&token={quote(token, safe='')}" if query else f"token={quote(token, safe='')}"
        return urlunsplit((scheme, netloc, path, query, ""))

    raw_host = core_config.get_config("HOST")
    host_str = str(raw_host).strip().lower() if raw_host is not None else ""
    if host_str in _WILDCARD_HOSTS:
        connect_host = "127.0.0.1"
    elif host_str == "::":
        connect_host = "[::1]"
    else:
        connect_host = str(raw_host).strip()

    raw_port = core_config.get_config("PORT")
    port = int(raw_port) if isinstance(raw_port, (int, str)) and str(raw_port).strip().isdigit() else 8765
    query = f"token={quote(token, safe='')}" if token else ""
    return urlunsplit(("ws", f"{connect_host}:{port}", f"/ws/{encoded_bot}", query, ""))


class CoreSocket:
    """标识一次活跃的核心桥接会话句柄。"""

    def __init__(self, route_bot_id: str) -> None:
        self.route_bot_id = route_bot_id
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def mark_closed(self) -> None:
        self._closed = True


class CoreBridge:
    """经标准 /ws/{route_bot_id} 二进制帧与早柚核心通信，零宿主内部耦合。"""

    def __init__(self, route_bot_id: str, *, ws_url_override: str = "") -> None:
        self.route_bot_id = route_bot_id
        self._ws_url_override = ws_url_override
        self._socket: CoreSocket | None = None
        self._sender: Callable[[bytes], Awaitable[None]] | None = None
        self._outbound_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=_OUTBOUND_QUEUE_MAX)
        self._stop_event = asyncio.Event()
        self._supervisor: asyncio.Task[None] | None = None
        self._conn: Connection | None = None
        self._active_url = ""

    @property
    def attached(self) -> bool:
        return self._socket is not None and not self._socket.closed

    @property
    def connected(self) -> bool:
        return self._conn is not None

    @property
    def ws_url(self) -> str:
        return self._active_url

    async def attach(self, sender: Callable[[bytes], Awaitable[None]]) -> CoreSocket:
        if self._socket is not None and not self._socket.closed:
            self._sender = sender
            return self._socket

        self._stop_event.clear()
        self._sender = sender
        socket = CoreSocket(self.route_bot_id)
        self._socket = socket
        self._supervisor = asyncio.create_task(
            self._supervise_link(socket),
            name=f"WxWorkUID.core_ws.{self.route_bot_id}",
        )
        return socket

    async def detach(self, socket: CoreSocket) -> None:
        if self._socket is not socket:
            return
        self._socket = None
        socket.mark_closed()
        self._stop_event.set()
        conn = self._conn
        self._conn = None
        if conn is not None:
            await conn.close()
        sup = self._supervisor
        self._supervisor = None
        if sup is not None and not sup.done():
            sup.cancel()
            await asyncio.gather(sup, return_exceptions=True)
        logger.info(f"[WxWorkUID] 已从核心注销 WS 连接 {self.route_bot_id}")

    async def shutdown(self) -> None:
        socket = self._socket
        if socket is not None:
            await self.detach(socket)
        else:
            self._stop_event.set()
            sup = self._supervisor
            self._supervisor = None
            if sup is not None and not sup.done():
                sup.cancel()
                await asyncio.gather(sup, return_exceptions=True)
        self._sender = None

    async def push(self, msg: MessageReceive) -> None:
        """编码 MessageReceive 为二进制帧并异步入队上报核心（绝不阻塞调用方）。"""
        if not self.attached:
            return
        raw = msgspec.json.encode(msg)
        try:
            self._outbound_queue.put_nowait(raw)
        except asyncio.QueueFull:
            logger.warning(f"[WxWorkUID] 核心上报队列已满，丢弃一条消息（route={self.route_bot_id}）")

    async def _supervise_link(self, socket: CoreSocket) -> None:
        attempt = 0
        while not self._stop_event.is_set() and not socket.closed:
            override = self._ws_url_override or core_ws_url_override()
            url = resolve_core_ws_url(self.route_bot_id, override_url=override)
            self._active_url = redact_url_tokens(url)
            try:
                async with connect(
                    url,
                    open_timeout=10.0,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                    max_size=_MAX_WS_SIZE,
                ) as conn:
                    self._conn = conn
                    attempt = 0
                    logger.info(f"[WxWorkUID] 已连接早柚核心 WS 路由 /ws/{self.route_bot_id}")
                    await self._pump_bidirectional(conn, socket)
            except asyncio.CancelledError:
                raise
            except (OSError, ConnectionClosed, InvalidHandshake, InvalidURI, TimeoutError) as exc:
                if self._stop_event.is_set() or socket.closed:
                    break
                delay = _BACKOFF_STEPS[min(attempt, len(_BACKOFF_STEPS) - 1)]
                attempt += 1
                safe_err = redact_url_tokens(str(exc))
                # 启动初期核心端口可能尚未就绪，首次失败只打 debug 避免刷屏。
                if attempt <= 2:
                    logger.debug(
                        f"[WxWorkUID] 等待早柚核心 /ws/{self.route_bot_id} 就绪（{delay:.1f}s 后重试）: {safe_err}"
                    )
                else:
                    logger.warning(f"[WxWorkUID] 核心 /ws/{self.route_bot_id} 断开（{delay:.1f}s 后重连）: {safe_err}")
                await self._wait_retry(delay)
            finally:
                self._conn = None

    async def _pump_bidirectional(self, conn: Connection, socket: CoreSocket) -> None:
        recv_task = asyncio.create_task(
            self._recv_loop(conn, socket),
            name=f"WxWorkUID.core_recv.{self.route_bot_id}",
        )
        send_task = asyncio.create_task(
            self._send_loop(conn, socket),
            name=f"WxWorkUID.core_send.{self.route_bot_id}",
        )
        try:
            _, pending = await asyncio.wait(
                {recv_task, send_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(recv_task, send_task, return_exceptions=True)
        finally:
            for task in (recv_task, send_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(recv_task, send_task, return_exceptions=True)

    async def _recv_loop(self, conn: Connection, socket: CoreSocket) -> None:
        async for raw in conn:
            if self._stop_event.is_set() or socket.closed:
                break
            sender = self._sender
            if sender is None:
                continue
            payload = raw if isinstance(raw, bytes) else raw.encode("utf-8")
            await sender(payload)

    async def _send_loop(self, conn: Connection, socket: CoreSocket) -> None:
        while not self._stop_event.is_set() and not socket.closed:
            payload = await self._outbound_queue.get()
            try:
                await conn.send(payload)
            except (ConnectionClosed, OSError):
                # 断线未发出的帧放回队列尾部，重连后补发。
                try:
                    self._outbound_queue.put_nowait(payload)
                except asyncio.QueueFull:
                    pass
                raise
            finally:
                self._outbound_queue.task_done()

    async def _wait_retry(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
        except TimeoutError:
            return
