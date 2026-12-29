"""WxWorkUID 对外公开调用门面（供其他早柚插件复用长连接与 wecom-cli 能力）。"""

from __future__ import annotations

from pathlib import Path
from collections.abc import Sequence

from ..wxwork_cli.models import WeComCliError, CliErrorDetail
from ..wxwork_cli.services import WeComCliService
from ..wxwork_adapter.runtime import current_runtime
from ..wxwork_protocol.models import (
    JsonValue,
    MediaType,
    JsonObject,
    WsResponseError,
    MediaUploadResult,
)


def get_cli_service(*, bot_id: str = "", route_bot_id: str = "") -> WeComCliService:
    """获取指定企业微信机器人的 wecom-cli 服务门面。"""
    service = current_runtime().find_cli_service(route_bot_id=route_bot_id, bot_id=bot_id)
    if service is None:
        raise WeComCliError(
            ("wecom-cli",),
            1,
            CliErrorDetail(
                code=893201,
                error_type="BotNotConfigured",
                message="未找到已启用 CLI 能力的企业微信机器人，请先在 WxWorkUID 配置 BotID 与 Secret。",
            ),
        )
    return service


async def call_wecom_cli(
    command_path: Sequence[str] | str,
    payload: JsonObject | None = None,
    *,
    bot_id: str = "",
    route_bot_id: str = "",
    dry_run: bool = False,
    page_count: int | None = None,
    output_dir: Path | None = None,
    timeout: float | None = None,
) -> JsonValue:
    """调用任意 wecom-cli 命令并返回剥离元信息后的业务结果。"""
    service = get_cli_service(bot_id=bot_id, route_bot_id=route_bot_id)
    result = await service.invoke(
        command_path,
        payload,
        dry_run=dry_run,
        page_count=page_count,
        output_dir=output_dir,
        timeout=timeout,
    )
    return result.require_ok()


async def send_wecom_proactive(
    chatid: str,
    chat_type: int,
    content: str,
    *,
    bot_id: str = "",
    route_bot_id: str = "",
) -> str:
    """经当前在线长连接主动推送一条 Markdown 消息，返回请求 req_id。"""
    runner = current_runtime().find_runner(route_bot_id=route_bot_id, bot_id=bot_id)
    if runner is None or runner.ws_client is None or not runner.ws_client.connected:
        raise WsResponseError("aibot_send_msg", -1, "找不到已连接的企业微信机器人长连接")
    resp = await runner.ws_client.send_proactive_markdown(chatid, chat_type, content)
    return resp.headers.req_id


async def upload_wecom_media(
    media_type: MediaType,
    filename: str,
    data: bytes,
    *,
    bot_id: str = "",
    route_bot_id: str = "",
) -> MediaUploadResult:
    """经当前在线长连接分片上传临时素材（3 天有效），返回 MediaUploadResult。"""
    runner = current_runtime().find_runner(route_bot_id=route_bot_id, bot_id=bot_id)
    if runner is None or runner.ws_client is None or not runner.ws_client.connected:
        raise WsResponseError("aibot_upload_media_init", -1, "找不到已连接的企业微信机器人长连接")
    return await runner.ws_client.upload_media(media_type, filename, data)


__all__ = [
    "WeComCliError",
    "WeComCliService",
    "WsResponseError",
    "call_wecom_cli",
    "get_cli_service",
    "send_wecom_proactive",
    "upload_wecom_media",
]
