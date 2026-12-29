"""wecom-cli 全业务品类强类型服务门面（覆盖消息/邮件/文档全系/待办/日程/微盘/素材/用户信息/会议/通讯录）。"""

from __future__ import annotations

from pathlib import Path
from collections.abc import Sequence

from .client import WeComCliClient
from .models import (
    CliCallResult,
    SchemaService,
    WeComIdentity,
    CapabilityProbeItem,
    parse_identity_context,
)
from ..wxwork_config.config import DOWNLOADS_DIR
from ..wxwork_protocol.models import JsonObject


def _split_action(action: str) -> list[str]:
    """同时支持点号路径（cells.get）与空格路径（cells get）。"""
    normalized = action.strip().replace(".", " ")
    return [part for part in normalized.split() if part]


class WeComCliService:
    """面向插件与 AI 工具的企业微信全量 CLI 业务服务层。"""

    def __init__(self, client: WeComCliClient) -> None:
        self._client = client

    @property
    def client(self) -> WeComCliClient:
        return self._client

    # ── 通用与发现 ──────────────────────────────────────────────

    async def version(self) -> str:
        return await self._client.version()

    async def auth_status(self) -> str:
        return await self._client.auth_status()

    async def ensure_authorized(self, *, force_reinit: bool = False) -> bool:
        return await self._client.ensure_authorized(force_reinit=force_reinit)

    async def doctor(self, phases: str = "env,crypto,net") -> CliCallResult:
        return await self._client.doctor(phases=phases)

    async def schema_list(self) -> list[SchemaService]:
        return await self._client.schema_list()

    async def schema_get(self, method_name: str) -> CliCallResult:
        return await self._client.schema_get(method_name)

    async def probe_capabilities(self) -> list[CapabilityProbeItem]:
        return await self._client.probe_capabilities()

    async def invoke(
        self,
        command_path: Sequence[str] | str,
        payload: JsonObject | None = None,
        *,
        dry_run: bool = False,
        page_count: int | None = None,
        output_dir: Path | None = None,
        timeout: float | None = None,
    ) -> CliCallResult:
        parts = _split_action(command_path) if isinstance(command_path, str) else list(command_path)
        return await self._client.call(
            parts,
            payload,
            dry_run=dry_run,
            page_count=page_count,
            output_dir=output_dir,
            timeout=timeout,
        )

    # ── 1. 用户信息（identity） ──────────────────────────────────

    async def whoami(self) -> WeComIdentity:
        res = await self._client.call(["identity", "whoami"])
        res.require_ok()
        return parse_identity_context(res.identity_context)

    # ── 2. 消息（message / chat） ────────────────────────────────

    async def message_sessions_list(self) -> CliCallResult:
        return await self._client.call(["message", "aibot", "sessions", "list"])

    async def message_aibot_send(
        self,
        chat_id: str,
        msg_type: str,
        *,
        markdown_content: str = "",
        media_id: str = "",
        video_title: str = "",
        video_description: str = "",
    ) -> CliCallResult:
        payload: JsonObject = {"chat_id": chat_id, "msg_type": msg_type}
        if msg_type == "markdown":
            payload["markdown"] = {"content": markdown_content}
        elif msg_type == "image":
            payload["image"] = {"media_id": media_id}
        elif msg_type == "file":
            payload["file"] = {"media_id": media_id}
        elif msg_type == "voice":
            payload["voice"] = {"media_id": media_id}
        elif msg_type == "video":
            video_obj: JsonObject = {"media_id": media_id}
            if video_title:
                video_obj["title"] = video_title
            if video_description:
                video_obj["description"] = video_description
            payload["video"] = video_obj
        return await self._client.call(["message", "aibot", "send"], payload)

    async def message_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["message", *_split_action(action)], payload)

    async def chat_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["chat", *_split_action(action)], payload)

    # ── 3. 邮件（mail） ──────────────────────────────────────────

    async def mail_search(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["mail", "search"], payload)

    async def mail_get(self, encode_mail_id: str) -> CliCallResult:
        return await self._client.call(["mail", "get"], {"encode_mail_id": encode_mail_id})

    async def mail_send(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["mail", "send"], payload)

    async def mail_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["mail", *_split_action(action)], payload)

    # ── 4. 文档（doc：在线文档 / 脑图 / 流程图 / 文档管理） ────────

    async def doc_create(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "create"], payload)

    async def doc_import(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "import"], payload)

    async def doc_search(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "search"], payload)

    async def doc_contents_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "contents", "get"], payload)

    async def doc_contents_append(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "contents", "append"], payload)

    async def doc_contents_overwrite(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "contents", "overwrite"], payload)

    async def doc_minds_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "minds", "get"], payload)

    async def doc_flowcharts_pages_list(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "flowcharts", "pages", "list"], payload)

    async def doc_members_update(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "members", "update"], payload)

    async def doc_names_update(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "names", "update"], payload)

    async def doc_rules_update(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["doc", "rules", "update"], payload)

    async def doc_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["doc", *_split_action(action)], payload)

    # ── 5. 在线表格（sheet，全量 65+ 子命令） ────────────────────

    async def sheet_create(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["sheet", "create"], payload)

    async def sheet_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["sheet", "get"], payload)

    async def sheet_workbook_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["sheet", "workbook", "get"], payload)

    async def sheet_cells_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["sheet", "cells", "get"], payload)

    async def sheet_cells_set(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["sheet", "cells", "set"], payload)

    async def sheet_cells_batchset(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["sheet", "cells", "batchset"], payload)

    async def sheet_cells_append(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["sheet", "cells", "append"], payload)

    async def sheet_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["sheet", *_split_action(action)], payload)

    # ── 6. 智能表格（smartsheet，全量 27 子命令） ────────────────

    async def smartsheet_create(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartsheet", "create"], payload)

    async def smartsheet_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartsheet", "get"], payload)

    async def smartsheet_records_list(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartsheet", "records", "list"], payload)

    async def smartsheet_records_add(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartsheet", "records", "add"], payload)

    async def smartsheet_records_update(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartsheet", "records", "update"], payload)

    async def smartsheet_records_delete(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartsheet", "records", "delete"], payload)

    async def smartsheet_invoke(
        self,
        action: str,
        payload: JsonObject | None = None,
        *,
        output_dir: Path | None = None,
    ) -> CliCallResult:
        parts = _split_action(action)
        is_download = parts[-1:] == ["download"]
        target_dir = output_dir or (DOWNLOADS_DIR if is_download else None)
        return await self._client.call(
            ["smartsheet", *parts],
            payload,
            output_dir=target_dir,
            isolate_download_dir=is_download and output_dir is None,
        )

    # ── 7. 智能文档（smartpage，全量 11 子命令） ─────────────────

    async def smartpage_create(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartpage", "create"], payload)

    async def smartpage_pages_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartpage", "pages", "get"], payload)

    async def smartpage_pages_append(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartpage", "pages", "append"], payload)

    async def smartpage_pages_overwrite(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["smartpage", "pages", "overwrite"], payload)

    async def smartpage_invoke(
        self,
        action: str,
        payload: JsonObject | None = None,
        *,
        output_dir: Path | None = None,
    ) -> CliCallResult:
        parts = _split_action(action)
        is_download = parts[-1:] == ["download"]
        target_dir = output_dir or (DOWNLOADS_DIR if is_download else None)
        return await self._client.call(
            ["smartpage", *parts],
            payload,
            output_dir=target_dir,
            isolate_download_dir=is_download and output_dir is None,
        )

    # ── 8. PPT 演示文稿（slide，全量 8 子命令） ──────────────────

    async def slide_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["slide", "get"], payload)

    async def slide_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["slide", *_split_action(action)], payload)

    # ── 9. 待办（todo，全量 6 子命令） ───────────────────────────

    async def todo_list(self, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["todo", "list"], payload or {})

    async def todo_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["todo", "get"], payload)

    async def todo_create(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["todo", "create"], payload)

    async def todo_update(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["todo", "update"], payload)

    async def todo_finish(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["todo", "finish"], payload)

    async def todo_delete(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["todo", "delete"], payload)

    async def todo_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["todo", *_split_action(action)], payload)

    # ── 10. 日程（calendar，全量 7 子命令） ──────────────────────

    async def calendar_list(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["calendar", "schedules", "list"], payload)

    async def calendar_search(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["calendar", "schedules", "search"], payload)

    async def calendar_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["calendar", "schedules", "get"], payload)

    async def calendar_create(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["calendar", "schedules", "create"], payload)

    async def calendar_update(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["calendar", "schedules", "update"], payload)

    async def calendar_cancel(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["calendar", "schedules", "cancel"], payload)

    async def calendar_free_list(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["calendar", "schedules", "free", "list"], payload)

    async def calendar_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        parts = _split_action(action)
        if parts and parts[0] != "schedules":
            parts = ["schedules", *parts]
        return await self._client.call(["calendar", *parts], payload)

    # ── 11. 微盘（disk，全量 7 子命令） ──────────────────────────

    async def disk_files_list(self, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["disk", "files", "list"], payload or {"limit": 20})

    async def disk_files_search(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["disk", "files", "search"], payload)

    async def disk_files_get(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["disk", "files", "get"], payload)

    async def disk_files_upload(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["disk", "files", "upload"], payload)

    async def disk_files_download(
        self,
        payload: JsonObject,
        *,
        output_dir: Path | None = None,
    ) -> CliCallResult:
        return await self._client.call(
            ["disk", "files", "download"],
            payload,
            output_dir=output_dir or DOWNLOADS_DIR,
            isolate_download_dir=output_dir is None,
        )

    async def disk_files_rename(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["disk", "files", "rename"], payload)

    async def disk_folders_create(self, payload: JsonObject) -> CliCallResult:
        return await self._client.call(["disk", "folders", "create"], payload)

    async def disk_invoke(
        self,
        action: str,
        payload: JsonObject | None = None,
        *,
        output_dir: Path | None = None,
    ) -> CliCallResult:
        parts = _split_action(action)
        is_download = parts[-1:] == ["download"]
        target_dir = output_dir or (DOWNLOADS_DIR if is_download else None)
        return await self._client.call(
            ["disk", *parts],
            payload,
            output_dir=target_dir,
            isolate_download_dir=is_download and output_dir is None,
        )

    # ── 12. 素材（media，全量 2 子命令） ─────────────────────────

    async def media_upload(self, file_path: str, *, media_type: str = "") -> CliCallResult:
        payload: JsonObject = {"file_path": file_path}
        if media_type:
            payload["type"] = media_type
        return await self._client.call(["media", "upload"], payload)

    async def media_download(
        self,
        media_id: str,
        *,
        output_dir: Path | None = None,
    ) -> CliCallResult:
        return await self._client.call(
            ["media", "download"],
            {"media_id": media_id},
            output_dir=output_dir or DOWNLOADS_DIR,
            isolate_download_dir=output_dir is None,
        )

    # ── 13. 会议与通讯录（meeting / contact，授权后立即可用） ─────

    async def meeting_invoke(self, action: str, payload: JsonObject | None = None) -> CliCallResult:
        return await self._client.call(["meeting", *_split_action(action)], payload)

    async def contact_users_search(self, keywords: str) -> CliCallResult:
        return await self._client.call(["contact", "users", "search"], {"keywords": keywords})
