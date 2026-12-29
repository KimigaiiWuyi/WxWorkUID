"""WxWorkUID WebConsole 控制中心页面与管理 API。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import BaseModel

from gsuid_core.webconsole.plugin_page import (
    ApiOk,
    ApiFail,
    PluginAPI,
    api_ok,
    api_fail,
    register_plugin_page,
)

from ..wxwork_api import get_cli_service
from ..wxwork_cli.binary import install_wecom_cli, resolve_wecom_cli
from ..wxwork_cli.models import WeComCliError
from ..wxwork_config.config import cli_settings, blacklist_set, configured_master_ids
from ..wxwork_adapter.runtime import current_runtime
from ..wxwork_protocol.models import JsonObject, to_json_value

WEB_DIR = Path(__file__).with_name("web")

register_plugin_page(
    title="企微控制中心",
    static_dir=WEB_DIR,
    page_id="console",
    description="查看企业微信机器人长连接状态、wecom-cli 能力授权、最近会话与快捷自检。",
    confirm_message="即将打开 WxWorkUID 控制中心页面。",
    title_i18n={
        "zh-CN": "企微控制中心",
        "en-US": "WeCom Control Center",
        "ja-JP": "WeCom コントロールセンター",
    },
    description_i18n={
        "zh-CN": "查看企业微信机器人长连接状态、wecom-cli 能力授权、最近会话与快捷自检。",
        "en-US": "Inspect WeCom bot WebSocket connections, wecom-cli capability authorization, and recent sessions.",
        "ja-JP": "WeCom ボット接続状態、wecom-cli 権限、最近のセッションを確認します。",
    },
    confirm_message_i18n={
        "zh-CN": "即将打开 WxWorkUID 控制中心页面。",
        "en-US": "Open the WxWorkUID Control Center.",
        "ja-JP": "WxWorkUID コントロールセンターを開きます。",
    },
    icon="bot",
)

api = PluginAPI(prefix="/api/wxworkuid")


class BotTargetReq(BaseModel):
    bot_id: str = ""
    route_bot_id: str = ""


class CliInvokeReq(BaseModel):
    command_path: str
    params: dict[str, object] | None = None
    bot_id: str = ""
    route_bot_id: str = ""
    dry_run: bool = False


@api.get("/status")
async def wxwork_web_status() -> ApiOk:
    rt = current_runtime()
    bots = [runner.status_view().to_dict() for runner in rt.list_runners()]
    cli_cfg = cli_settings()
    binary = await resolve_wecom_cli(cli_cfg.binary_path)

    cli_info: JsonObject = {
        "installed": binary is not None,
        "binary_path": str(binary) if binary is not None else "",
        "version": "",
        "auth_status": "unknown",
        "identity": "",
        "owner_userid": "",
        "owner_in_masters": False,
    }
    masters = configured_master_ids()
    try:
        service = get_cli_service()
        ver, status = await asyncio.gather(service.version(), service.auth_status())
        cli_info["version"] = ver
        cli_info["auth_status"] = status
        cli_info["concurrency"] = service.client.concurrency_stats()
        if status == "authorized":
            identity = await service.whoami()
            cli_info["identity"] = identity.public_summary()
            cli_info["owner_userid"] = identity.owner_userid
            cli_info["owner_in_masters"] = bool(identity.owner_userid and identity.owner_userid in masters)
            runner = rt.find_runner()
            if runner is not None:
                runner.identities.update_from_whoami(identity)
    except WeComCliError as exc:
        cli_info["error"] = str(exc)

    return api_ok(
        {
            "bots": bots,
            "cli": cli_info,
            "identities": rt.identity_snapshot(),
            "blacklist_count": len(blacklist_set()),
        }
    )


@api.post("/identities/refresh")
async def wxwork_web_identities_refresh(req: BotTargetReq) -> ApiOk | ApiFail:
    rt = current_runtime()
    runner = rt.find_runner(route_bot_id=req.route_bot_id, bot_id=req.bot_id)
    try:
        service = get_cli_service(route_bot_id=req.route_bot_id, bot_id=req.bot_id)
        if runner is not None:
            await runner.identities.refresh_from_cli(service)
        else:
            await service.whoami()
    except WeComCliError as exc:
        return api_fail(str(exc))
    return api_ok(
        {"identities": rt.identity_snapshot(route_bot_id=req.route_bot_id, bot_id=req.bot_id)}, msg="名称缓存已刷新"
    )


@api.get("/capabilities")
async def wxwork_web_capabilities(bot_id: str = "") -> ApiOk | ApiFail:
    try:
        service = get_cli_service(bot_id=bot_id)
        items = await service.probe_capabilities()
    except WeComCliError as exc:
        return api_fail(str(exc))
    return api_ok({"capabilities": [item.to_dict() for item in items]})


@api.get("/sessions")
async def wxwork_web_sessions(bot_id: str = "") -> ApiOk | ApiFail:
    try:
        service = get_cli_service(bot_id=bot_id)
        res = await service.message_sessions_list()
        data = res.require_ok()
    except WeComCliError as exc:
        return api_fail(str(exc))
    return api_ok({"result": data})


@api.get("/schema")
async def wxwork_web_schema(bot_id: str = "") -> ApiOk | ApiFail:
    try:
        service = get_cli_service(bot_id=bot_id)
        services = await service.schema_list()
    except WeComCliError as exc:
        return api_fail(str(exc))
    rows: list[JsonObject] = [
        {
            "name": svc.name,
            "description": svc.description,
            "method_count": len(svc.methods),
            "methods": [{"name": m.name, "description": m.description} for m in svc.methods],
        }
        for svc in services
    ]
    return api_ok({"services": rows, "total_services": len(rows)})


@api.post("/reconnect")
async def wxwork_web_reconnect(req: BotTargetReq) -> ApiOk:
    msg = await current_runtime().force_reconnect(route_bot_id=req.route_bot_id, bot_id=req.bot_id)
    return api_ok({"message": msg}, msg=msg)


@api.post("/cli/auth")
async def wxwork_web_cli_auth(req: BotTargetReq) -> ApiOk | ApiFail:
    try:
        service = get_cli_service(route_bot_id=req.route_bot_id, bot_id=req.bot_id)
        await service.ensure_authorized(force_reinit=True)
        identity = await service.whoami()
    except WeComCliError as exc:
        return api_fail(str(exc))
    return api_ok({"identity": identity.public_summary()}, msg="授权同步成功")


@api.post("/cli/doctor")
async def wxwork_web_cli_doctor(req: BotTargetReq) -> ApiOk | ApiFail:
    try:
        service = get_cli_service(route_bot_id=req.route_bot_id, bot_id=req.bot_id)
        res = await service.doctor("env,crypto,net")
    except WeComCliError as exc:
        return api_fail(str(exc))
    return api_ok({"ok": res.ok, "output": res.raw_stdout.strip()})


@api.post("/cli/install")
async def wxwork_web_cli_install() -> ApiOk | ApiFail:
    ok, msg = await install_wecom_cli()
    if not ok:
        return api_fail(msg)
    return api_ok({"message": msg}, msg=msg)


@api.post("/cli/invoke")
async def wxwork_web_cli_invoke(req: CliInvokeReq) -> ApiOk | ApiFail:
    payload: JsonObject | None = None
    if req.params is not None:
        payload = {str(k): to_json_value(v) for k, v in req.params.items()}
    try:
        service = get_cli_service(route_bot_id=req.route_bot_id, bot_id=req.bot_id)
        res = await service.invoke(req.command_path, payload, dry_run=req.dry_run)
        data = res.require_ok()
    except WeComCliError as exc:
        return api_fail(str(exc))
    return api_ok({"data": data})
