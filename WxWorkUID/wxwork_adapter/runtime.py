"""企业微信适配器运行时管理（多机器人长连接守护、热重载与 CLI 绑定）。"""

from __future__ import annotations

import sys
import time
import asyncio
from types import ModuleType
from dataclasses import dataclass

from websockets.exceptions import InvalidURI, ConnectionClosed, InvalidHandshake

from gsuid_core.logger import logger

from .inbound import InboundContext, callbacks_to_receive, template_card_event_to_receive
from .outbound import OutboundSender
from .core_bridge import CoreBridge, CoreSocket
from .context_store import MsgDeduplicator, ReplyContextStore, AssistantCallAggregator
from .identity_cache import IdentityDirectory
from ..wxwork_cli.client import WeComCliClient
from ..wxwork_cli.models import WeComCliError
from ..wxwork_cli.security import cleanup_expired_temp_paths
from ..wxwork_cli.services import WeComCliService
from ..wxwork_config.config import (
    DOWNLOADS_DIR,
    MEDIA_CACHE_DIR,
    BotSettings,
    load_bots,
    cli_settings,
    blacklist_set,
    userid_alias_dict,
    media_cache_ttl_hours,
)
from ..wxwork_cli.concurrency import KeyedSerialQueue, ConcurrencyLimiter
from ..wxwork_protocol.models import (
    JsonObject,
    WsResponseError,
    EventCallbackBody,
    MessageCallbackBody,
)
from ..wxwork_protocol.ws_client import WeComWsClient

_QUEUE_MAX = 1000
_WATCH_INTERVAL = 2.0
_CLEANUP_INTERVAL = 3600.0
_MAX_BACKOFF_SECONDS = 60.0
_SLOT_MODULE_NAME = "_wxworkuid_runtime_slot"


@dataclass(frozen=True)
class BotStatusView:
    name: str
    bot_id: str
    route_bot_id: str
    platform_bot_id: str
    ws_url: str
    online: bool
    connected_seconds: int
    attempts: int
    kicked: bool
    last_error: str
    cli_enabled: bool
    stream_enabled: bool

    def to_dict(self) -> JsonObject:
        return {
            "name": self.name,
            "bot_id": self.bot_id,
            "route_bot_id": self.route_bot_id,
            "platform_bot_id": self.platform_bot_id,
            "ws_url": self.ws_url,
            "online": self.online,
            "connected_seconds": self.connected_seconds,
            "attempts": self.attempts,
            "kicked": self.kicked,
            "last_error": self.last_error,
            "cli_enabled": self.cli_enabled,
            "stream_enabled": self.stream_enabled,
        }


class BotRunner:
    """单个企业微信智能机器人的长连接与 CLI 运行容器。"""

    def __init__(self, settings: BotSettings) -> None:
        self.settings = settings
        self._bridge = CoreBridge(settings.route_bot_id)
        self._core_socket: CoreSocket | None = None
        self._attach_lock = asyncio.Lock()
        self._dedup = MsgDeduplicator()
        self._contexts = ReplyContextStore()
        self._aggregator = AssistantCallAggregator()
        self._identities = IdentityDirectory()
        self._stop_event = asyncio.Event()
        self._ws: WeComWsClient | None = None
        cli_cfg = cli_settings()
        self._sender = OutboundSender(
            get_ws=lambda: self._ws,
            push_core=self._bridge.push,
            contexts=self._contexts,
            settings=settings,
            max_concurrency=cli_cfg.io_max_concurrency,
        )
        self._queue: asyncio.Queue[list[tuple[str, MessageCallbackBody]]] = asyncio.Queue(maxsize=_QUEUE_MAX)
        self._inbound_limiter = ConcurrencyLimiter(cli_cfg.io_max_concurrency)
        self._inbound_session_queues = KeyedSerialQueue()
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._supervisor: asyncio.Task[None] | None = None
        self._worker: asyncio.Task[None] | None = None
        self._cli_init_task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._connected_at: float | None = None
        self._attempts = 0
        self._last_error = ""
        self._kicked = False

        self._cli_client = WeComCliClient(
            bot_id=settings.bot_id,
            secret=settings.secret,
            config_dir=settings.cli_config_dir,
            binary_path=cli_cfg.binary_path,
            auto_install=cli_cfg.auto_install,
            default_timeout=cli_cfg.timeout,
            max_concurrency=cli_cfg.max_concurrency,
        )
        self._cli_service = WeComCliService(self._cli_client)

    @property
    def ws_client(self) -> WeComWsClient | None:
        return self._ws

    @property
    def cli_service(self) -> WeComCliService:
        return self._cli_service

    @property
    def identities(self) -> IdentityDirectory:
        return self._identities

    @property
    def core_connected(self) -> bool:
        return self._bridge.connected

    @property
    def online(self) -> bool:
        return self._connected_at is not None and self._ws is not None and self._ws.connected

    async def start(self) -> None:
        if self._supervisor is not None and not self._supervisor.done():
            return
        self._stop_event.clear()
        self._worker = asyncio.create_task(
            self._consume_messages(),
            name=f"WxWorkUID.events.{self.settings.route_bot_id}",
        )
        self._supervisor = asyncio.create_task(
            self._supervise(),
            name=f"WxWorkUID.link.{self.settings.route_bot_id}",
        )
        if self.settings.enable_cli:
            self._cli_init_task = asyncio.create_task(
                self._bootstrap_cli(),
                name=f"WxWorkUID.cli.{self.settings.route_bot_id}",
            )

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake.set()
        for task_attr in ("_supervisor", "_worker", "_cli_init_task"):
            task = self._pop_task(task_attr)
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        self._aggregator.clear()
        await self._identities.shutdown()
        await self._cancel_inbound_tasks()
        await self._sender.shutdown()
        ws = self._ws
        self._ws = None
        if ws is not None:
            await ws.close()
        self._core_socket = None
        self._connected_at = None
        await self._bridge.shutdown()
        logger.info(f"[WxWorkUID] 机器人 {self.settings.label} 已停止")

    def _pop_task(self, attr: str) -> asyncio.Task[None] | None:
        if attr == "_supervisor":
            task, self._supervisor = self._supervisor, None
            return task
        if attr == "_worker":
            task, self._worker = self._worker, None
            return task
        task, self._cli_init_task = self._cli_init_task, None
        return task

    def apply_settings(self, settings: BotSettings) -> None:
        self.settings = settings
        cli_cfg = cli_settings()
        self._sender.apply_settings(settings, max_concurrency=cli_cfg.io_max_concurrency)
        self._inbound_limiter.set_limit(cli_cfg.io_max_concurrency)
        self._cli_client.update_runtime_options(
            binary_path=cli_cfg.binary_path,
            auto_install=cli_cfg.auto_install,
            default_timeout=cli_cfg.timeout,
            max_concurrency=cli_cfg.max_concurrency,
        )

    async def force_reconnect(self) -> str:
        self._kicked = False
        self._attempts = 0
        self._wake.set()
        ws = self._ws
        if ws is not None and ws.connected:
            await ws.close()
            return "已断开当前企业微信长连接，正在重连"
        return "已触发企业微信长连接重连"

    def status_view(self) -> BotStatusView:
        uptime = int(max(0.0, time.time() - self._connected_at)) if self._connected_at is not None else 0
        return BotStatusView(
            name=self.settings.label,
            bot_id=self.settings.bot_id,
            route_bot_id=self.settings.route_bot_id,
            platform_bot_id=self.settings.platform_bot_id,
            ws_url=self.settings.ws_url,
            online=self.online,
            connected_seconds=uptime,
            attempts=self._attempts,
            kicked=self._kicked,
            last_error=self._last_error,
            cli_enabled=self.settings.enable_cli,
            stream_enabled=self.settings.stream_enabled,
        )

    def describe(self) -> str:
        view = self.status_view()
        state = "已连接" if view.online else ("已被其他实例顶下线" if view.kicked else "未连接")
        lines = [
            f"机器人: {view.name}",
            f"状态: {state}",
            f"连接标识: {view.route_bot_id}",
            f"平台标识: {view.platform_bot_id}",
            f"流式回复: {'开启' if view.stream_enabled else '关闭'}",
            f"CLI 能力: {'开启' if view.cli_enabled else '关闭'}",
        ]
        if view.online:
            lines.append(f"在线时长: {_format_duration(view.connected_seconds)}")
        lines.append(f"连续失败: {view.attempts} 次")
        if view.last_error:
            lines.append(f"最近错误: {view.last_error}")
        return "\n".join(lines)

    async def _bootstrap_cli(self) -> None:
        try:
            await self._cli_client.ensure_authorized()
            await self._identities.refresh_from_cli(self._cli_service)
        except WeComCliError as exc:
            logger.warning(f"[WxWorkUID] 机器人 {self.settings.label} 初始化 wecom-cli 失败: {exc}")
        except asyncio.CancelledError:
            raise

    async def _supervise(self) -> None:
        while not self._stop_event.is_set():
            failed = False
            kicked_this_round = False
            try:
                kicked_this_round = await self._run_once()
            except asyncio.CancelledError:
                raise
            except (
                OSError,
                ConnectionClosed,
                InvalidHandshake,
                InvalidURI,
                TimeoutError,
                WsResponseError,
            ) as exc:
                failed = True
                self._last_error = str(exc)
                logger.warning(f"[WxWorkUID] {self.settings.label} 长连接异常: {exc}")
            finally:
                self._connected_at = None

            if self._stop_event.is_set():
                break

            if kicked_this_round and not self.settings.reconnect_on_kicked:
                self._kicked = True
                self._last_error = "收到 disconnected_event：同一 BotID 被新连接顶替，已停止自动重连"
                logger.warning(f"[WxWorkUID] {self.settings.label} {self._last_error}")
                await self._wake.wait()
                self._wake.clear()
                continue

            if failed:
                self._attempts += 1
                if self.settings.max_reconnect and self._attempts > self.settings.max_reconnect:
                    self._last_error = f"连续失败 {self._attempts} 次已达上限，停止重连"
                    logger.error(f"[WxWorkUID] {self.settings.label} {self._last_error}")
                    break

            delay = min(
                _MAX_BACKOFF_SECONDS,
                float(self.settings.reconnect_interval) * (2 ** min(self._attempts, 4)),
            )
            await self._sleep(delay)

    async def _run_once(self) -> bool:
        ws = WeComWsClient(
            bot_id=self.settings.bot_id,
            secret=self.settings.secret,
            ws_url=self.settings.ws_url,
            heartbeat_interval=self.settings.heartbeat_interval,
        )
        ws.bind(
            on_message=self._on_message_callback,
            on_event=self._on_event_callback,
            on_kicked=self._on_kicked,
        )

        async def on_ready() -> None:
            self._connected_at = time.time()
            self._attempts = 0
            self._kicked = False
            self._last_error = ""
            await self._attach_core()
            logger.success(
                f"[WxWorkUID] 机器人 {self.settings.label} 已连接企业微信长连接（bot_id={self.settings.bot_id}）"
            )

        async def on_closed() -> None:
            self._connected_at = None
            logger.warning(f"[WxWorkUID] 机器人 {self.settings.label} 长连接已断开")

        try:
            await ws.open()
            self._ws = ws
            await ws.serve_connection(on_ready, on_closed)
            return ws.was_kicked
        finally:
            if self._ws is ws:
                self._ws = None
            await ws.close()
            await self._detach_core()

    async def _on_kicked(self) -> None:
        self._kicked = True

    async def _on_message_callback(self, req_id: str, body: MessageCallbackBody) -> None:
        if self._dedup.seen_or_mark(body.msgid):
            logger.debug(f"[WxWorkUID] 忽略重复消息回调 msgid={body.msgid}")
            return

        assistant_task_id = ""
        if body.compat_info is not None and body.compat_info.from_ai_assistant is not None:
            assistant_task_id = body.compat_info.from_ai_assistant.task_id

        self._contexts.remember(
            req_id=req_id,
            msg_id=body.msgid,
            chat_id=body.chatid,
            chat_type=body.chattype,
            user_id=body.from_user.userid,
            ai_assistant_task_id=assistant_task_id,
        )

        ready_batch = self._aggregator.push(req_id, body, self._queue)
        if ready_batch is None:
            return
        try:
            self._queue.put_nowait(ready_batch)
        except asyncio.QueueFull:
            logger.warning(f"[WxWorkUID] {self.settings.label} 入站消息队列已满，丢弃一条消息")

    async def _on_event_callback(self, req_id: str, body: EventCallbackBody) -> None:
        if self._dedup.seen_or_mark(body.msgid):
            return

        event_type = body.event.eventtype
        ws = self._ws
        if event_type == "enter_chat":
            welcome = self.settings.welcome_text.strip()
            if welcome and ws is not None and ws.connected:
                try:
                    await ws.respond_welcome_text(req_id, welcome)
                except WsResponseError as exc:
                    logger.warning(f"[WxWorkUID] 回复欢迎语失败: {exc}")
            return

        if event_type == "feedback_event":
            fb = body.event.feedback_event
            if fb is not None:
                logger.info(
                    f"[WxWorkUID] 收到用户反馈 id={fb.id} type={fb.type} "
                    f"reasons={fb.inaccurate_reason_list} content_len={len(fb.content)}"
                )
            return

        if event_type == "template_card_event":
            self._contexts.remember(
                req_id=req_id,
                msg_id=body.msgid,
                chat_id=body.chatid,
                chat_type=body.chattype,
                user_id=body.from_user.userid,
            )
            self._record_and_maybe_refresh_identity(body.from_user.userid, body.chattype, body.chatid)
            msg = template_card_event_to_receive(body, self._build_inbound_context())
            if msg is not None:
                await self._bridge.push(msg)

    def _build_inbound_context(self) -> InboundContext:
        aliases = userid_alias_dict()

        def _resolve_user(uid: str) -> str:
            name, _ = self._identities.resolve_user_name(uid, aliases)
            return name

        def _resolve_group(cid: str) -> str:
            return self._identities.resolve_group_name(cid, aliases)

        return InboundContext(
            platform_bot_id=self.settings.platform_bot_id,
            bot_self_id=self.settings.bot_id,
            forward_template_card_click=self.settings.forward_template_card_click,
            blacklist=blacklist_set(),
            resolve_user_name=_resolve_user,
            resolve_group_name=_resolve_group,
        )

    def _record_and_maybe_refresh_identity(self, user_id: str, chat_type: str, chat_id: str) -> None:
        self._identities.record_seen(user_id, chat_type=chat_type, chat_id=chat_id)
        if not self.settings.enable_cli:
            return
        aliases = userid_alias_dict()
        _, src = self._identities.resolve_user_name(user_id, aliases)
        missing_group = (
            chat_type == "group" and bool(chat_id) and not self._identities.resolve_group_name(chat_id, aliases)
        )
        if src == "userid" or missing_group:
            self._identities.trigger_background_refresh(self._cli_service)

    async def _consume_messages(self) -> None:
        while True:
            batch = await self._queue.get()
            self._queue.task_done()
            task = asyncio.create_task(
                self._process_inbound_batch(batch),
                name=f"WxWorkUID.in.{self.settings.route_bot_id}",
            )
            self._inbound_tasks.add(task)
            task.add_done_callback(self._on_inbound_task_done)

    async def _process_inbound_batch(self, batch: list[tuple[str, MessageCallbackBody]]) -> None:
        if not batch:
            return
        primary = batch[0][1]
        self._record_and_maybe_refresh_identity(primary.from_user.userid, primary.chattype, primary.chatid)
        session_key = (
            f"group:{primary.chatid}"
            if primary.chattype == "group" and primary.chatid
            else f"direct:{primary.from_user.userid}"
        )
        # 不同会话并行下载解密入站媒体，同一会话内严格 FIFO 保序。
        async with self._inbound_session_queues.hold(session_key):
            async with self._inbound_limiter.slot():
                msg = await callbacks_to_receive(batch, self._build_inbound_context())
                if msg is not None:
                    await self._bridge.push(msg)

    def _on_inbound_task_done(self, task: asyncio.Task[None]) -> None:
        self._inbound_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(f"[WxWorkUID] 入站消息处理异常: {exc}")

    async def _cancel_inbound_tasks(self) -> None:
        tasks = list(self._inbound_tasks)
        self._inbound_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _attach_core(self) -> None:
        async with self._attach_lock:
            if self._core_socket is None:
                self._core_socket = await self._bridge.attach(self._sender)

    async def _detach_core(self) -> None:
        async with self._attach_lock:
            socket = self._core_socket
            if socket is None:
                return
            self._core_socket = None
            await self._bridge.detach(socket)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(0.5, seconds))
        except TimeoutError:
            pass
        finally:
            self._wake.clear()


class AdapterManager:
    """管理全部企业微信机器人运行实例与配置热更新。"""

    def __init__(self) -> None:
        self._runners: dict[str, BotRunner] = {}
        self._standalone_cli: dict[str, tuple[str, WeComCliService]] = {}
        self._stop_event = asyncio.Event()
        self._watcher: asyncio.Task[None] | None = None
        self._last_cleanup_at = 0.0

    async def start(self) -> None:
        if self._watcher is not None and not self._watcher.done():
            return
        self._stop_event.clear()
        await _stop_previous_manager(self)
        await self._maybe_cleanup_temp_files(force=True)
        await self._reconcile()
        self._watcher = asyncio.create_task(self._watch(), name="WxWorkUID.manager")
        logger.info("[WxWorkUID] 企业微信适配器运行时已启动")

    async def stop(self) -> None:
        self._stop_event.set()
        watcher = self._watcher
        self._watcher = None
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

        runners = list(self._runners.values())
        self._runners.clear()
        self._standalone_cli.clear()
        if runners:
            await asyncio.gather(*(runner.stop() for runner in runners))
        logger.info("[WxWorkUID] 企业微信适配器运行时已停止")

    def list_runners(self) -> list[BotRunner]:
        return list(self._runners.values())

    def find_runner(self, *, route_bot_id: str = "", bot_id: str = "") -> BotRunner | None:
        if route_bot_id and route_bot_id in self._runners:
            return self._runners[route_bot_id]
        if bot_id:
            for runner in self._runners.values():
                if runner.settings.bot_id == bot_id:
                    return runner
        if len(self._runners) == 1:
            return next(iter(self._runners.values()))
        return None

    def find_cli_service(self, *, route_bot_id: str = "", bot_id: str = "") -> WeComCliService | None:
        runner = self.find_runner(route_bot_id=route_bot_id, bot_id=bot_id)
        if runner is not None and runner.settings.enable_cli:
            return runner.cli_service
        for item in self._runners.values():
            if item.settings.enable_cli:
                return item.cli_service
        # 仅启用 CLI 而未启动长连接时按 bot_id 复用单例服务，保证并发锁与排队共享。
        configured = load_bots()
        for cfg in configured:
            if not cfg.enable_cli:
                continue
            if bot_id and cfg.bot_id != bot_id:
                continue
            cli_cfg = cli_settings()
            if cfg.bot_id in self._standalone_cli:
                cached_secret, cached_svc = self._standalone_cli[cfg.bot_id]
                if cached_secret == cfg.secret:
                    cached_svc.client.update_runtime_options(
                        binary_path=cli_cfg.binary_path,
                        auto_install=cli_cfg.auto_install,
                        default_timeout=cli_cfg.timeout,
                        max_concurrency=cli_cfg.max_concurrency,
                    )
                    return cached_svc
            client = WeComCliClient(
                bot_id=cfg.bot_id,
                secret=cfg.secret,
                config_dir=cfg.cli_config_dir,
                binary_path=cli_cfg.binary_path,
                auto_install=cli_cfg.auto_install,
                default_timeout=cli_cfg.timeout,
                max_concurrency=cli_cfg.max_concurrency,
            )
            svc = WeComCliService(client)
            self._standalone_cli[cfg.bot_id] = (cfg.secret, svc)
            return svc
        return None

    def describe(self, *, route_bot_id: str = "", bot_id: str = "") -> str:
        runner = self.find_runner(route_bot_id=route_bot_id, bot_id=bot_id)
        if runner is not None:
            return runner.describe()
        if not self._runners:
            return "未启动任何企业微信机器人连接，请检查插件配置中的总开关与机器人列表（BotID / Secret）。"
        return "\n\n".join(item.describe() for item in self._runners.values())

    def identity_snapshot(self, *, route_bot_id: str = "", bot_id: str = "") -> JsonObject:
        from ..wxwork_config.config import configured_master_ids

        aliases = userid_alias_dict()
        masters = configured_master_ids()
        runner = self.find_runner(route_bot_id=route_bot_id, bot_id=bot_id)
        if runner is not None:
            return runner.identities.snapshot(manual_aliases=aliases, masters=masters)
        return {
            "bot_name": "",
            "owner_userid": "",
            "owner_name": "",
            "owner_in_masters": False,
            "cached_users_count": 0,
            "cached_groups_count": 0,
            "manual_aliases_count": len(aliases),
            "recent_users": [],
        }

    async def force_reconnect(self, *, route_bot_id: str = "", bot_id: str = "") -> str:
        runner = self.find_runner(route_bot_id=route_bot_id, bot_id=bot_id)
        if runner is None:
            return "未找到目标企业微信机器人连接"
        return f"{runner.settings.label}: {await runner.force_reconnect()}"

    async def _watch(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=_WATCH_INTERVAL)
            except TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            await self._reconcile()
            await self._maybe_cleanup_temp_files(force=False)

    async def _maybe_cleanup_temp_files(self, *, force: bool) -> None:
        now = time.monotonic()
        if not force and (now - self._last_cleanup_at) < _CLEANUP_INTERVAL:
            return
        self._last_cleanup_at = now
        ttl = media_cache_ttl_hours()
        if ttl <= 0:
            return
        removed = await asyncio.to_thread(
            cleanup_expired_temp_paths,
            (DOWNLOADS_DIR, MEDIA_CACHE_DIR),
            max_age_hours=ttl,
        )
        if removed > 0:
            logger.info(f"[WxWorkUID] 已自动清理过期临时媒体/下载条目 {removed} 项（TTL={ttl}h）")

    async def _reconcile(self) -> None:
        wanted = {cfg.route_bot_id: cfg for cfg in load_bots()}

        for route, runner in list(self._runners.items()):
            if route not in wanted:
                del self._runners[route]
                await runner.stop()
                continue
            target = wanted[route]
            if _needs_reconnect(runner.settings, target):
                del self._runners[route]
                await runner.stop()
                logger.info(f"[WxWorkUID] 机器人 {target.label} 连接配置变更，正在重启")
                continue
            if target != runner.settings:
                runner.apply_settings(target)
                logger.info(f"[WxWorkUID] 机器人 {target.label} 运行参数已热更新")

        for route, cfg in wanted.items():
            if route in self._runners:
                continue
            runner = BotRunner(cfg)
            self._runners[route] = runner
            await runner.start()
            logger.info(f"[WxWorkUID] 机器人 {cfg.label} 已启动（route={route}）")


def _needs_reconnect(old: BotSettings, new: BotSettings) -> bool:
    return (
        old.bot_id != new.bot_id
        or old.secret != new.secret
        or old.ws_url != new.ws_url
        or old.route_bot_id != new.route_bot_id
        or old.heartbeat_interval != new.heartbeat_interval
        or old.enable_cli != new.enable_cli
    )


def _format_duration(total: int) -> str:
    hours, rem = divmod(max(0, total), 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


class _RuntimeSlotModule(ModuleType):
    manager: AdapterManager | None = None


adapter_runtime = AdapterManager()


def current_runtime() -> AdapterManager:
    if _SLOT_MODULE_NAME in sys.modules:
        slot = sys.modules[_SLOT_MODULE_NAME]
        if isinstance(slot, _RuntimeSlotModule) and slot.manager is not None:
            return slot.manager
    return adapter_runtime


async def _stop_previous_manager(new_manager: AdapterManager) -> None:
    previous: AdapterManager | None = None
    if _SLOT_MODULE_NAME in sys.modules:
        slot = sys.modules[_SLOT_MODULE_NAME]
        if isinstance(slot, _RuntimeSlotModule):
            previous = slot.manager
            slot.manager = new_manager
    else:
        slot = _RuntimeSlotModule(_SLOT_MODULE_NAME)
        slot.manager = new_manager
        sys.modules[_SLOT_MODULE_NAME] = slot

    if previous is not None and previous is not new_manager:
        logger.info("[WxWorkUID] 检测到重载前遗留的运行时，正在停止旧实例")
        await previous.stop()
