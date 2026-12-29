"""WxWorkUID 配置定义与读取。"""

from __future__ import annotations

import re
import hashlib
from copy import deepcopy
from pathlib import Path
from dataclasses import dataclass

from gsuid_core.config import core_config
from gsuid_core.logger import logger
from gsuid_core.data_store import get_res_path
from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsDivider,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsListStrConfig,
    GsRepeatGroupConfig,
)
from gsuid_core.utils.plugins_config.gs_config import StringConfig

DEFAULT_WS_URL = "wss://openws.work.weixin.qq.com"
DEFAULT_ROUTE_BOT_ID = "WxWork"
DEFAULT_PLATFORM_BOT_ID = "wxwork"

MAIN_PATH: Path = get_res_path("WxWorkUID")
CONFIG_PATH: Path = MAIN_PATH / "config.json"
CLI_PROFILES_DIR: Path = MAIN_PATH / "cli_profiles"
DOWNLOADS_DIR: Path = MAIN_PATH / "downloads"
MEDIA_CACHE_DIR: Path = MAIN_PATH / "media_cache"

for _dir in (MAIN_PATH, CLI_PROFILES_DIR, DOWNLOADS_DIR, MEDIA_CACHE_DIR):
    _dir.mkdir(parents=True, exist_ok=True)

_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")

BOT_TEMPLATE: dict[str, GSC] = {
    "name": GsStrConfig(
        title="机器人名称",
        desc="配置列表中展示的名称，留空则使用连接标识或 BotID。",
        data="",
    ),
    "enable": GsBoolConfig(
        title="启用此机器人",
        desc="关闭后仅停用该条机器人长连接与 CLI 实例。",
        data=True,
    ),
    "bot_id": GsStrConfig(
        title="BotID",
        desc="企业微信智能机器人后台获取的 BotID（长连接凭证）。",
        data="",
    ),
    "secret": GsStrConfig(
        title="Secret",
        desc="企业微信智能机器人长连接专用 Secret。",
        data="",
        secret=True,
    ),
    "route_bot_id": GsStrConfig(
        title="连接标识",
        desc="在核心中注册的 WS 连接标识（WS_BOT_ID），多机器人时不可重复。",
        data=DEFAULT_ROUTE_BOT_ID,
    ),
    "platform_bot_id": GsStrConfig(
        title="平台标识",
        desc="上报消息时携带的 bot_id，插件和数据库据此区分平台。",
        data=DEFAULT_PLATFORM_BOT_ID,
    ),
    "ws_url": GsStrConfig(
        title="长连接地址",
        desc="企业微信智能机器人 WebSocket 地址，默认 wss://openws.work.weixin.qq.com。",
        data=DEFAULT_WS_URL,
    ),
    "welcome_text": GsStrConfig(
        title="进入会话欢迎语",
        desc="用户当天首次进入机器人单聊时自动回复的文本；留空则不自动回复。",
        data="",
    ),
    "stream_enabled": GsBoolConfig(
        title="启用流式回复",
        desc="开启后回复纯文本/Markdown 消息优先使用 stream 协议发送，支持思考过程展示。",
        data=False,
    ),
    "enable_cli": GsBoolConfig(
        title="启用 wecom-cli 能力",
        desc="开启后自动使用该机器人的 BotID/Secret 初始化独立 wecom-cli 凭据目录。",
        data=True,
    ),
}

CONFIG_DEFAULT: dict[str, GSC] = {
    "_DividerRuntime": GsDivider("运行控制", ""),
    "enable": GsBoolConfig(
        title="启用适配器",
        desc="总开关，关闭后所有企业微信机器人连接都不启动。",
        data=True,
    ),
    "core_ws_url": GsStrConfig(
        title="核心 WS 地址覆盖",
        desc="留空自动连接当前早柚核心本地回环 /ws/{route_bot_id}（兼容主进程与独立进程双模）。",
        data="",
    ),
    "heartbeat_interval": GsIntConfig(
        title="心跳间隔（秒）",
        desc="向企业微信发送 ping 保活请求的周期，官方建议 30 秒。",
        data=30,
        max_value=300,
    ),
    "reconnect_interval": GsIntConfig(
        title="重连基础间隔（秒）",
        desc="断线后等待多少秒重连，连续失败时采用上限 60 秒的指数退避。",
        data=5,
        max_value=300,
    ),
    "max_reconnect": GsIntConfig(
        title="最大连续重连次数",
        desc="0 表示持续重连直到恢复。",
        data=0,
        max_value=10000,
    ),
    "reconnect_on_kicked": GsBoolConfig(
        title="被顶号后自动重连",
        desc="同一 BotID 仅允许一个有效长连接；收到 disconnected_event 时默认不重连以避免互踢。",
        data=False,
    ),
    "_DividerInbound": GsDivider("消息与过滤", ""),
    "forward_template_card_click": GsBoolConfig(
        title="转发模板卡片点击事件",
        desc="开启后将模板卡片按钮的 event_key 转为入站消息交给核心处理。",
        data=True,
    ),
    "blacklist": GsListStrConfig(
        title="黑名单 UserID",
        desc="黑名单中的企业微信 userid 发来的消息将被忽略。",
        data=[],
    ),
    "userid_alias_map": GsListStrConfig(
        title="成员/群名称映射表",
        desc="手动补全企微 userid 或群 chatid 对应的显示名，格式为「ID=姓名」（优先级高于自动缓存）。",
        data=[],
    ),
    "_DividerCli": GsDivider("wecom-cli 配置", ""),
    "cli_binary_path": GsStrConfig(
        title="wecom-cli 路径",
        desc="留空则自动探测系统或 npm 全局安装目录中的原生 wecom-cli 可执行文件。",
        data="",
    ),
    "cli_auto_install": GsBoolConfig(
        title="缺失时自动安装 @wecom/cli",
        desc="开启后若未找到 wecom-cli，尝试执行 npm install -g @wecom/cli。",
        data=False,
    ),
    "cli_timeout": GsIntConfig(
        title="CLI 命令超时（秒）",
        desc="单次 wecom-cli 子进程调用的最大等待时间。",
        data=60,
        max_value=600,
    ),
    "cli_max_concurrency": GsIntConfig(
        title="CLI 最大并发子进程数",
        desc="允许同时并发执行的 wecom-cli 子进程数量，超出时异步 FIFO 排队，不阻塞主进程。",
        data=8,
        max_value=64,
    ),
    "io_max_concurrency": GsIntConfig(
        title="消息收发最大并发数",
        desc="允许同时并发处理的不同会话入站/出站任务上限，同一会话内严格 FIFO 排队。",
        data=16,
        max_value=64,
    ),
    "ai_require_approval_for_destructive": GsBoolConfig(
        title="高风险写/删/改权走主人审批",
        desc="开启后文档覆写/改成员权限、删待办、取消日程等高危操作须走 wecom_cli_invoke 经主人审批中心确认。",
        data=True,
    ),
    "ai_require_approval_for_all_writes": GsBoolConfig(
        title="全部写操作强制主人审批",
        desc="开启后除覆写/删除外，文档追加、表格写入、微盘上传等所有写操作均须经主人审批确认（零信任防注入）。",
        data=False,
    ),
    "ai_allow_private_domains_in_group": GsBoolConfig(
        title="允许群聊调用隐私域工具",
        desc="默认关闭：邮件/待办/日程/微盘/会话/whoami 仅限主人私聊触发，防止群聊旁观者泄露与群记忆污染。",
        data=False,
    ),
    "cli_upload_allowed_dirs": GsListStrConfig(
        title="允许上传的本地目录白名单",
        desc="留空则拦截敏感路径后放行常规目录；填入后仅允许上传这些目录及插件下载目录内的文件。",
        data=[],
    ),
    "media_cache_ttl_hours": GsIntConfig(
        title="临时媒体与下载缓存保留时长（小时）",
        desc="自动清理 downloads 与 media_cache 中超过该时长的解密/下载文件，0 表示不自动清理。",
        data=24,
        max_value=720,
    ),
    "_DividerBots": GsDivider("智能机器人列表", ""),
    "bots": GsRepeatGroupConfig(
        title="机器人列表",
        desc="每条记录对应一个企业微信智能机器人（BotID + Secret），修改后 2 秒内自动热更新。",
        data=[deepcopy(BOT_TEMPLATE)],
        template=BOT_TEMPLATE,
    ),
}

wxwork_config = StringConfig("WxWorkUID", CONFIG_PATH, CONFIG_DEFAULT)


@dataclass(frozen=True)
class CliSettings:
    binary_path: str
    auto_install: bool
    timeout: float
    max_concurrency: int
    io_max_concurrency: int


@dataclass(frozen=True)
class BotSettings:
    name: str
    enable: bool
    bot_id: str
    secret: str
    route_bot_id: str
    platform_bot_id: str
    ws_url: str
    welcome_text: str
    stream_enabled: bool
    enable_cli: bool
    heartbeat_interval: int
    reconnect_interval: int
    max_reconnect: int
    reconnect_on_kicked: bool
    forward_template_card_click: bool

    @property
    def label(self) -> str:
        return self.name or self.route_bot_id or self.bot_id

    @property
    def cli_config_dir(self) -> Path:
        return CLI_PROFILES_DIR / safe_profile_key(self.bot_id or self.route_bot_id)


def safe_profile_key(raw: str) -> str:
    """将 BotID 映射为安全且稳定的本地目录名。"""
    cleaned = _SAFE_KEY_RE.sub("_", raw.strip()).strip("._-")
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    if not cleaned:
        return f"bot_{digest}"
    return f"{cleaned[:32]}_{digest}"


def _read_bool(key: str, default: bool) -> bool:
    if key not in wxwork_config.config:
        return default
    item = wxwork_config.config[key]
    if isinstance(item, GsBoolConfig):
        return item.data
    return default


def _read_int(key: str, default: int, *, minimum: int = 0) -> int:
    if key not in wxwork_config.config:
        return default
    item = wxwork_config.config[key]
    if isinstance(item, GsIntConfig):
        return max(minimum, item.data)
    return default


def _read_str(key: str, default: str) -> str:
    if key not in wxwork_config.config:
        return default
    item = wxwork_config.config[key]
    if isinstance(item, GsStrConfig):
        return item.data.strip()
    return default


def _row_str(row: dict[str, GSC], key: str, default: str) -> str:
    if key in row:
        item = row[key]
        if isinstance(item, GsStrConfig):
            return item.data.strip()
    return default


def _row_bool(row: dict[str, GSC], key: str, default: bool) -> bool:
    if key in row:
        item = row[key]
        if isinstance(item, GsBoolConfig):
            return item.data
    return default


def cli_settings() -> CliSettings:
    return CliSettings(
        binary_path=_read_str("cli_binary_path", ""),
        auto_install=_read_bool("cli_auto_install", False),
        timeout=float(_read_int("cli_timeout", 60, minimum=5)),
        max_concurrency=_read_int("cli_max_concurrency", 8, minimum=1),
        io_max_concurrency=_read_int("io_max_concurrency", 16, minimum=1),
    )


def core_ws_url_override() -> str:
    return _read_str("core_ws_url", "")


def is_destructive_approval_required() -> bool:
    return _read_bool("ai_require_approval_for_destructive", True)


def is_all_writes_approval_required() -> bool:
    return _read_bool("ai_require_approval_for_all_writes", False)


def is_private_domains_allowed_in_group() -> bool:
    return _read_bool("ai_allow_private_domains_in_group", False)


def cli_upload_allowed_dirs() -> tuple[Path, ...]:
    if "cli_upload_allowed_dirs" not in wxwork_config.config:
        return ()
    item = wxwork_config.config["cli_upload_allowed_dirs"]
    if not isinstance(item, GsListStrConfig):
        return ()
    return tuple(Path(raw.strip()) for raw in item.data if raw.strip())


def media_cache_ttl_hours() -> int:
    return _read_int("media_cache_ttl_hours", 24, minimum=0)


def configured_master_ids() -> frozenset[str]:
    """读取核心 core_config['masters']，作为主人身份的唯一可信事实源。"""
    raw = core_config.get_config("masters")
    if isinstance(raw, list):
        return frozenset(str(item).strip() for item in raw if str(item).strip())
    return frozenset()


def userid_alias_dict() -> dict[str, str]:
    """解析 userid_alias_map（支持 ID=名称 或 ID:名称），用于入站昵称与群名补全。"""
    if "userid_alias_map" not in wxwork_config.config:
        return {}
    item = wxwork_config.config["userid_alias_map"]
    if not isinstance(item, GsListStrConfig):
        return {}
    mapping: dict[str, str] = {}
    for raw_entry in item.data:
        line = raw_entry.strip()
        if not line:
            continue
        sep = "=" if "=" in line else (":" if ":" in line else "")
        if not sep:
            continue
        uid, _, display = line.partition(sep)
        uid_clean = uid.strip()
        name_clean = display.strip()
        if uid_clean and name_clean:
            mapping[uid_clean] = name_clean
    return mapping


def blacklist_set() -> frozenset[str]:
    if "blacklist" not in wxwork_config.config:
        return frozenset()
    item = wxwork_config.config["blacklist"]
    if isinstance(item, GsListStrConfig):
        return frozenset(uid.strip() for uid in item.data if uid.strip())
    return frozenset()


def load_bots() -> list[BotSettings]:
    """读取全部已启用且配置了凭据的企业微信机器人。"""
    if not _read_bool("enable", True):
        return []
    if "bots" not in wxwork_config.config:
        return []
    group_item = wxwork_config.config["bots"]
    if not isinstance(group_item, GsRepeatGroupConfig):
        return []

    heartbeat_interval = _read_int("heartbeat_interval", 30, minimum=5)
    reconnect_interval = _read_int("reconnect_interval", 5, minimum=1)
    max_reconnect = _read_int("max_reconnect", 0, minimum=0)
    reconnect_on_kicked = _read_bool("reconnect_on_kicked", False)
    forward_card = _read_bool("forward_template_card_click", True)

    result: list[BotSettings] = []
    seen_routes: set[str] = set()
    seen_bot_ids: set[str] = set()

    for row in group_item.data:
        if not _row_bool(row, "enable", True):
            continue
        bot_id = _row_str(row, "bot_id", "")
        secret = _row_str(row, "secret", "")
        if not bot_id or not secret:
            continue
        route_bot_id = _row_str(row, "route_bot_id", DEFAULT_ROUTE_BOT_ID) or DEFAULT_ROUTE_BOT_ID
        platform_bot_id = _row_str(row, "platform_bot_id", DEFAULT_PLATFORM_BOT_ID) or DEFAULT_PLATFORM_BOT_ID
        if route_bot_id in seen_routes:
            logger.warning(f"[WxWorkUID] 连接标识 {route_bot_id} 重复，已跳过重复项")
            continue
        if bot_id in seen_bot_ids:
            logger.warning(f"[WxWorkUID] BotID {bot_id} 重复，企业微信单 Bot 仅允许一条长连接，已跳过重复项")
            continue
        seen_routes.add(route_bot_id)
        seen_bot_ids.add(bot_id)
        result.append(
            BotSettings(
                name=_row_str(row, "name", ""),
                enable=True,
                bot_id=bot_id,
                secret=secret,
                route_bot_id=route_bot_id,
                platform_bot_id=platform_bot_id,
                ws_url=_row_str(row, "ws_url", DEFAULT_WS_URL) or DEFAULT_WS_URL,
                welcome_text=_row_str(row, "welcome_text", ""),
                stream_enabled=_row_bool(row, "stream_enabled", False),
                enable_cli=_row_bool(row, "enable_cli", True),
                heartbeat_interval=heartbeat_interval,
                reconnect_interval=reconnect_interval,
                max_reconnect=max_reconnect,
                reconnect_on_kicked=reconnect_on_kicked,
                forward_template_card_click=forward_card,
            )
        )
    return result
