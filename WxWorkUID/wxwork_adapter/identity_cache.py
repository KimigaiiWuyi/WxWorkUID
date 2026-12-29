"""企业微信成员昵称与群名自动补全缓存（whoami + sessions list + 手动映射表）。"""

from __future__ import annotations

import time
import asyncio
from collections import OrderedDict
from dataclasses import dataclass

from gsuid_core.logger import logger

from ..wxwork_cli.models import WeComCliError, WeComIdentity
from ..wxwork_cli.services import WeComCliService
from ..wxwork_protocol.models import JsonObject

_MAX_SEEN_USERS = 60
_DEFAULT_REFRESH_INTERVAL = 300.0


@dataclass(frozen=True)
class SeenUserRecord:
    user_id: str
    last_chat_type: str
    last_chat_id: str
    last_seen_at: float


class IdentityDirectory:
    """无阻塞维护企微成员显示名、群名与最近交互人员清单。"""

    def __init__(self) -> None:
        self._owner_userid = ""
        self._owner_name = ""
        self._bot_name = ""
        self._session_users: dict[str, str] = {}
        self._session_groups: dict[str, str] = {}
        self._seen: OrderedDict[str, SeenUserRecord] = OrderedDict()
        self._refresh_lock = asyncio.Lock()
        self._last_sessions_refresh = 0.0
        self._bg_tasks: set[asyncio.Task[None]] = set()

    @property
    def owner_userid(self) -> str:
        return self._owner_userid

    @property
    def owner_name(self) -> str:
        return self._owner_name

    def update_from_whoami(self, identity: WeComIdentity) -> None:
        if identity.owner_userid.strip():
            self._owner_userid = identity.owner_userid.strip()
        if identity.owner_name.strip():
            self._owner_name = identity.owner_name.strip()
        if identity.bot_name.strip():
            self._bot_name = identity.bot_name.strip()

    def update_from_sessions(self, sessions_data: object) -> int:
        """从 wecom-cli message aibot sessions list 返回体提取单聊人名与群聊群名。"""
        if not isinstance(sessions_data, dict) or "sessions" not in sessions_data:
            return 0
        raw_list = sessions_data["sessions"]
        if not isinstance(raw_list, list):
            return 0
        updated = 0
        for row in raw_list:
            if not isinstance(row, dict):
                continue
            chat_id = str(row["chat_id"]).strip() if "chat_id" in row and isinstance(row["chat_id"], str) else ""
            chat_name = (
                str(row["chat_name"]).strip() if "chat_name" in row and isinstance(row["chat_name"], str) else ""
            )
            chat_type = (
                str(row["chat_type"]).strip().lower()
                if "chat_type" in row and isinstance(row["chat_type"], str)
                else ""
            )
            if not chat_id or not chat_name:
                continue
            if chat_type == "single":
                self._session_users[chat_id] = chat_name
                updated += 1
            elif chat_type == "group":
                self._session_groups[chat_id] = chat_name
                updated += 1
        return updated

    def resolve_user_name(
        self,
        user_id: str,
        manual_aliases: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        """按优先级（手动映射 > whoami 授权人 > 最近单聊缓存 > userid 原值）解析用户显示名。"""
        uid = user_id.strip()
        if not uid:
            return "", "empty"
        if manual_aliases is not None and uid in manual_aliases and manual_aliases[uid].strip():
            return manual_aliases[uid].strip(), "alias"
        if uid == self._owner_userid and self._owner_name:
            return self._owner_name, "whoami"
        if uid in self._session_users and self._session_users[uid]:
            return self._session_users[uid], "session"
        return uid, "userid"

    def resolve_group_name(
        self,
        chat_id: str,
        manual_aliases: dict[str, str] | None = None,
    ) -> str:
        cid = chat_id.strip()
        if not cid:
            return ""
        if manual_aliases is not None and cid in manual_aliases and manual_aliases[cid].strip():
            return manual_aliases[cid].strip()
        if cid in self._session_groups:
            return self._session_groups[cid]
        return ""

    def record_seen(self, user_id: str, *, chat_type: str, chat_id: str) -> None:
        uid = user_id.strip()
        if not uid:
            return
        self._seen[uid] = SeenUserRecord(
            user_id=uid,
            last_chat_type=chat_type,
            last_chat_id=chat_id,
            last_seen_at=time.time(),
        )
        self._seen.move_to_end(uid)
        while len(self._seen) > _MAX_SEEN_USERS:
            self._seen.popitem(last=False)

    async def refresh_from_cli(
        self,
        service: WeComCliService,
        *,
        include_whoami: bool = True,
        include_sessions: bool = True,
    ) -> None:
        async with self._refresh_lock:
            tasks: list[asyncio.Task[None]] = []
            if include_whoami:
                tasks.append(asyncio.create_task(self._refresh_whoami(service)))
            if include_sessions:
                tasks.append(asyncio.create_task(self._refresh_sessions(service)))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    def trigger_background_refresh(
        self,
        service: WeComCliService,
        *,
        min_interval: float = _DEFAULT_REFRESH_INTERVAL,
    ) -> None:
        """非阻塞后台刷新会话名称缓存（单飞防抖，绝不阻塞消息入站）。"""
        now = time.monotonic()
        if self._refresh_lock.locked():
            return
        if self._last_sessions_refresh > 0 and (now - self._last_sessions_refresh) < min_interval:
            return
        task = asyncio.create_task(
            self.refresh_from_cli(
                service,
                include_whoami=not bool(self._owner_userid),
                include_sessions=True,
            ),
            name="WxWorkUID.identity_refresh",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_done)

    def snapshot(
        self,
        *,
        manual_aliases: dict[str, str],
        masters: frozenset[str],
    ) -> JsonObject:
        recent_rows: list[JsonObject] = []
        for rec in reversed(list(self._seen.values())):
            display_name, source = self.resolve_user_name(rec.user_id, manual_aliases)
            group_name = (
                self.resolve_group_name(rec.last_chat_id, manual_aliases) if rec.last_chat_type == "group" else ""
            )
            recent_rows.append(
                {
                    "user_id": rec.user_id,
                    "display_name": display_name,
                    "name_source": source,
                    "is_master": rec.user_id in masters,
                    "last_chat_type": rec.last_chat_type,
                    "last_chat_id": rec.last_chat_id,
                    "last_group_name": group_name,
                    "last_seen_at": int(rec.last_seen_at),
                }
            )
        return {
            "bot_name": self._bot_name,
            "owner_userid": self._owner_userid,
            "owner_name": self._owner_name,
            "owner_in_masters": bool(self._owner_userid and self._owner_userid in masters),
            "cached_users_count": len(self._session_users),
            "cached_groups_count": len(self._session_groups),
            "manual_aliases_count": len(manual_aliases),
            "recent_users": list(recent_rows),
        }

    async def shutdown(self) -> None:
        tasks = list(self._bg_tasks)
        self._bg_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _refresh_whoami(self, service: WeComCliService) -> None:
        try:
            ident = await service.whoami()
            self.update_from_whoami(ident)
        except WeComCliError as exc:
            logger.debug(f"[WxWorkUID] 后台刷新 whoami 缓存跳过: {exc}")

    async def _refresh_sessions(self, service: WeComCliService) -> None:
        self._last_sessions_refresh = time.monotonic()
        try:
            res = await service.message_sessions_list()
            if res.ok:
                self.update_from_sessions(res.data)
        except WeComCliError as exc:
            logger.debug(f"[WxWorkUID] 后台刷新 sessions 名称缓存跳过: {exc}")

    def _on_bg_done(self, task: asyncio.Task[None]) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.debug(f"[WxWorkUID] 身份缓存后台刷新异常: {exc}")
