"""WxWorkUID 主人管理与调试命令。"""

from __future__ import annotations

import json
import asyncio

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.models import Event

from ..wxwork_api import get_cli_service, send_wecom_proactive
from ..wxwork_cli.models import WeComCliError
from ..wxwork_config.config import blacklist_set, configured_master_ids
from ..wxwork_adapter.runtime import current_runtime
from ..wxwork_protocol.models import JsonObject, WsResponseError, to_json_value

sv = SV("WxWorkUID", pm=0, area="ALL")

_CLI_USAGE = (
    '用法：wxwork调cli <子命令> [JSON参数]\n示例：wxwork调cli identity whoami\n示例：wxwork调cli todo list {"limit": 5}'
)
_PUSH_USAGE = "用法：wxwork推送 <single|group> <chatid> <消息内容>"


def _parse_cli_command(raw_text: str) -> tuple[list[str], JsonObject | None]:
    text = raw_text.strip()
    if not text:
        raise ValueError("缺少子命令路径")

    json_pos = text.find("{")
    if json_pos < 0:
        parts = [item for item in text.replace(".", " ").split() if item]
        if not parts:
            raise ValueError("缺少子命令路径")
        return parts, None

    cmd_part = text[:json_pos].strip()
    json_part = text[json_pos:].strip()
    parts = [item for item in cmd_part.replace(".", " ").split() if item]
    if not parts:
        raise ValueError("缺少子命令路径")
    try:
        loaded = json.loads(json_part)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 参数解析失败: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("参数必须是 JSON 对象")
    return parts, {str(k): to_json_value(v) for k, v in loaded.items()}


@sv.on_command("状态", block=True)
async def wxwork_status(bot: Bot, ev: Event) -> None:
    rt = current_runtime()
    route_id = ev.WS_BOT_ID or ""
    status_text = rt.describe(route_bot_id=route_id, bot_id=ev.bot_self_id)
    cli_line = "CLI 状态: 未启用"
    owner_hint = ""
    try:
        service = get_cli_service(route_bot_id=route_id, bot_id=ev.bot_self_id)
        ver, auth = await asyncio.gather(service.version(), service.auth_status())
        cli_line = f"CLI 版本: {ver}\nCLI 授权: {auth}"
        if auth == "authorized":
            ident = await service.whoami()
            masters = configured_master_ids()
            in_masters = bool(ident.owner_userid and ident.owner_userid in masters)
            runner = rt.find_runner(route_bot_id=route_id, bot_id=ev.bot_self_id)
            if runner is not None:
                runner.identities.update_from_whoami(ident)
            master_badge = "✅ 已匹配" if in_masters else "⚠️ 未在 masters 中"
            owner_hint = f"\n授权人: {ident.public_summary()} | masters: {master_badge}"
    except WeComCliError as exc:
        cli_line = f"CLI 状态: 不可用（{exc}）"

    snap = rt.identity_snapshot(route_bot_id=route_id, bot_id=ev.bot_self_id)
    cache_line = (
        f"名称缓存: 成员 {snap['cached_users_count']} / 群聊 {snap['cached_groups_count']} "
        f"/ 手动映射 {snap['manual_aliases_count']}"
    )
    await bot.send(
        f"[WxWorkUID]\n{status_text}\n{cli_line}{owner_hint}\n{cache_line}\n黑名单人数: {len(blacklist_set())}"
    )


@sv.on_command("重连", block=True)
async def wxwork_reconnect(bot: Bot, ev: Event) -> None:
    msg = await current_runtime().force_reconnect(route_bot_id=ev.WS_BOT_ID or "", bot_id=ev.bot_self_id)
    await bot.send(f"[WxWorkUID] {msg}")


@sv.on_command("自检", block=True)
async def wxwork_doctor(bot: Bot, ev: Event) -> None:
    try:
        service = get_cli_service(route_bot_id=ev.WS_BOT_ID or "", bot_id=ev.bot_self_id)
        await service.ensure_authorized()
        ver, identity, doctor_res, probes = await asyncio.gather(
            service.version(),
            service.whoami(),
            service.doctor("env,crypto,net"),
            service.probe_capabilities(),
        )
    except WeComCliError as exc:
        await bot.send(f"[WxWorkUID 自检失败]\n{exc}")
        return

    status_map = {
        "authorized": "✅ 已授权",
        "authorized_limited": "⚠️ 已授权（业务受限）",
        "unauthorized": "❌ 未授权",
        "error": "⚠️ 异常",
    }
    lines = [
        "[WxWorkUID 自检]",
        f"CLI: {ver}",
        f"身份: {identity.public_summary()}",
        f"环境检测: {doctor_res.raw_stdout.strip()[:160] or 'ok'}",
        "能力探测:",
    ]
    for item in probes:
        badge = status_map[item.status] if item.status in status_map else item.status
        lines.append(f"- {item.title}: {badge}")
    await bot.send("\n".join(lines))


@sv.on_command("调cli", block=True)
async def wxwork_debug_cli(bot: Bot, ev: Event) -> None:
    try:
        cmd_parts, payload = _parse_cli_command(ev.text)
    except ValueError as exc:
        await bot.send(f"[WxWorkUID] {exc}\n{_CLI_USAGE}")
        return

    try:
        service = get_cli_service(route_bot_id=ev.WS_BOT_ID or "", bot_id=ev.bot_self_id)
        res = await service.invoke(cmd_parts, payload)
        data = res.require_ok()
    except WeComCliError as exc:
        await bot.send(f"[WxWorkUID CLI 错误]\n{exc}")
        return

    if len(res.raw_stdout) >= 65536:
        rendered = await asyncio.to_thread(json.dumps, data, ensure_ascii=False, indent=2)
    else:
        rendered = json.dumps(data, ensure_ascii=False, indent=2)
    if len(rendered) > 1500:
        rendered = f"{rendered[:1500]}\n…（已截断，共 {len(rendered)} 字符）"
    await bot.send(f"[WxWorkUID CLI] {' '.join(cmd_parts)}\n{rendered}")


@sv.on_command("推送", block=True)
async def wxwork_push_msg(bot: Bot, ev: Event) -> None:
    parts = ev.text.strip().split(maxsplit=2)
    if len(parts) < 3 or parts[0].lower() not in ("single", "group"):
        await bot.send(_PUSH_USAGE)
        return
    chat_type = 1 if parts[0].lower() == "single" else 2
    chatid = parts[1].strip()
    content = parts[2].strip()
    try:
        req_id = await send_wecom_proactive(
            chatid,
            chat_type,
            content,
            route_bot_id=ev.WS_BOT_ID or "",
            bot_id=ev.bot_self_id,
        )
    except WsResponseError as exc:
        await bot.send(f"[WxWorkUID] 主动推送失败：{exc}")
        return
    await bot.send(f"[WxWorkUID] 主动推送成功（req_id={req_id}）")
