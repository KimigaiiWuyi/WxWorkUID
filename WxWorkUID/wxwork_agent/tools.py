"""企业微信办公全量 CLI AI 工具集（masters 硬门、私密域禁群聊、高危审批闸与去重执行管线）。"""

from __future__ import annotations

import json
import asyncio
from collections.abc import Callable, Awaitable

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import check_high_risk_operator, visible_to_master_operator

from ..wxwork_api import get_cli_service
from ..wxwork_cli.models import CliCallResult, WeComCliError
from ..wxwork_cli.services import WeComCliService
from ..wxwork_config.config import (
    is_all_writes_approval_required,
    is_destructive_approval_required,
    is_private_domains_allowed_in_group,
)
from ..wxwork_protocol.models import JsonObject, to_json_value

_CAPABILITY_DOMAIN = "企业微信办公"
_MAX_RESULT_CHARS = 12000

_READ_ONLY_VERBS = frozenset({"list", "get", "search", "whoami", "calculate", "query", "download", "status"})
_DESTRUCTIVE_ACTIONS: dict[str, frozenset[str]] = {
    "doc": frozenset({"contents overwrite", "members update", "rules update"}),
    "smartpage": frozenset({"pages overwrite", "blocks update"}),
    "todo": frozenset({"delete"}),
    "calendar": frozenset({"cancel"}),
}
_DESTRUCTIVE_VERBS = frozenset({"delete", "remove", "clear"})


def _normalize_action(action: str) -> str:
    return " ".join(action.strip().replace(".", " ").lower().split())


def is_write_action(service: str, action: str) -> bool:
    """判定某业务子命令是否会修改远端或上传本地数据。"""
    del service
    norm = _normalize_action(action)
    if not norm:
        return False
    return norm.rsplit(" ", 1)[-1] not in _READ_ONLY_VERBS


def is_destructive_action(service: str, action: str) -> bool:
    """判定某业务子命令是否属于覆写、删除或权限变更类高风险写操作。"""
    svc = service.strip().lower()
    norm = _normalize_action(action)
    if not norm:
        return False
    if svc in _DESTRUCTIVE_ACTIONS and norm in _DESTRUCTIVE_ACTIONS[svc]:
        return True
    return norm.rsplit(" ", 1)[-1] in _DESTRUCTIVE_VERBS


def _private_group_guard(ctx: RunContext[ToolContext], domain_label: str) -> str | None:
    """默认禁止在多人群聊输出主人私密办公域数据，防旁观者泄露与群记忆污染。"""
    if is_private_domains_allowed_in_group():
        return None
    ev = ctx.deps.ev
    if ev is not None and ev.user_type == "group":
        return (
            f"⚠️ 「{domain_label}」属于主人私有办公数据，默认禁止在群聊中执行以防信息泄露。"
            "请私聊机器人操作，或在插件配置中显式开启 ai_allow_private_domains_in_group。"
        )
    return None


def _write_approval_redirect(service: str, action: str) -> str | None:
    norm = _normalize_action(action)
    if not norm:
        return None
    if is_all_writes_approval_required() and is_write_action(service, norm):
        return (
            f"⚠️ 当前已开启全部写操作审批模式，`{service} {norm}` "
            f'请改用 `wecom_cli_invoke(command_path="{service} {norm}", params_json=...)` '
            "经主人审批中心确认后再执行。"
        )
    if is_destructive_approval_required() and is_destructive_action(service, norm):
        return (
            f"⚠️ `{service} {norm}` 属于高风险覆写/删除/权限修改操作。"
            f'请改用 `wecom_cli_invoke(command_path="{service} {norm}", params_json=...)` '
            "经主人审批中心确认后再执行。"
        )
    return None


def _parse_params_json(params_json: str) -> tuple[JsonObject | None, str]:
    raw = params_json.strip()
    if not raw or raw == "{}":
        return {}, ""
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"params_json 不是合法 JSON: {exc}"
    if not isinstance(loaded, dict):
        return None, 'params_json 必须是 JSON 对象（例如 {"limit": 10}）'
    return {str(k): to_json_value(v) for k, v in loaded.items()}, ""


async def _format_cli_result_async(res: CliCallResult) -> str:
    if len(res.raw_stdout) >= 65536:
        return await asyncio.to_thread(_format_cli_result, res)
    return _format_cli_result(res)


def _format_cli_result(res: CliCallResult) -> str:
    if not res.ok:
        detail = res.error.format_user_message() if res.error is not None else (res.stderr or "调用失败")
        return f"操作失败：\n{detail}"
    rendered = json.dumps(res.data, ensure_ascii=False, indent=2)
    if len(rendered) > _MAX_RESULT_CHARS:
        rendered = f"{rendered[:_MAX_RESULT_CHARS]}\n…（结果已截断，原始长度 {len(rendered)} 字符）"
    return rendered


def _bot_route_hints(ctx: RunContext[ToolContext]) -> tuple[str, str]:
    ev = ctx.deps.ev
    if ev is None:
        return "", ""
    return ev.bot_self_id, ev.WS_BOT_ID or ""


async def _run_domain_action(
    ctx: RunContext[ToolContext],
    *,
    service_key: str,
    domain_label: str,
    action: str,
    params_json: str,
    invoker: Callable[[WeComCliService, str, JsonObject], Awaitable[CliCallResult]],
    private_domain: bool = False,
) -> str:
    if private_domain:
        group_block = _private_group_guard(ctx, domain_label)
        if group_block is not None:
            return group_block
    redirect = _write_approval_redirect(service_key, action)
    if redirect is not None:
        return redirect
    params, err = _parse_params_json(params_json)
    if err or params is None:
        return err
    bot_id, route_id = _bot_route_hints(ctx)
    try:
        service = get_cli_service(bot_id=bot_id, route_bot_id=route_id)
        res = await invoker(service, action, params)
    except WeComCliError as exc:
        return f"{domain_label}操作失败：\n{exc}"
    return await _format_cli_result_async(res)


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信用户信息：查询当前机器人名称与授权真人成员身份"],
    aliases=["企微·用户信息", "企微·我是谁", "企业微信·身份查询"],
    brief="查询企业微信当前机器人与授权成员的身份信息。",
    timeout=30.0,
    background=True,
    background_grace=5.0,
)
async def wecom_whoami(ctx: RunContext[ToolContext]) -> str:
    """查询企业微信当前机器人与授权成员的身份信息（identity whoami）。

    无需参数。注意：内部 userid / bot_id 仅供后续接口流转，面向用户回复时请只展示姓名。

    Args:
        ctx: 工具执行上下文
    """
    group_block = _private_group_guard(ctx, "用户信息")
    if group_block is not None:
        return group_block
    bot_id, route_id = _bot_route_hints(ctx)
    try:
        service = get_cli_service(bot_id=bot_id, route_bot_id=route_id)
        identity = await service.whoami()
    except WeComCliError as exc:
        return f"查询身份失败：\n{exc}"
    payload: JsonObject = {
        "bot_name": identity.bot_name,
        "bot_id": identity.bot_id,
        "owner_name": identity.owner_name,
        "owner_userid": identity.owner_userid,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信消息只读查询：获取机器人最近活跃会话列表与消息附件元信息"],
    aliases=["企微·会话列表", "企业微信·查会话"],
    brief="只读查询企业微信最近会话列表或消息附件。",
    timeout=60.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_message_action(
    ctx: RunContext[ToolContext],
    action: str = "aibot sessions list",
    params_json: str = "{}",
) -> str:
    """执行企业微信消息只读查询（wecom-cli message）。

    常用只读 action：
    - ``aibot sessions list``：获取最近活跃的单聊/群聊会话列表（无需参数）
    - ``files get``：根据消息媒体 ID 获取附件

    发送消息请改用带主人审批确认的 ``wecom_message_send``。

    Args:
        ctx: 工具执行上下文
        action: message 只读子命令路径，例如 "aibot sessions list"
        params_json: 传给 --json 的 JSON 对象字符串
    """
    norm = _normalize_action(action)
    if norm in ("aibot send", "send"):
        return "⚠️ 发送企业微信消息属于外部通信操作，请改用 `wecom_message_send` 经主人审批中心确认后发送。"
    group_block = _private_group_guard(ctx, "企业微信会话")
    if group_block is not None:
        return group_block
    params, err = _parse_params_json(params_json)
    if err or params is None:
        return err
    bot_id, route_id = _bot_route_hints(ctx)
    try:
        service = get_cli_service(bot_id=bot_id, route_bot_id=route_id)
        payload = None if norm == "aibot sessions list" and not params else params
        res = await service.message_invoke(action, payload)
    except WeComCliError as exc:
        return f"消息查询失败：\n{exc}"
    return await _format_cli_result_async(res)


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    approval="master",
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信外发消息（需主人审批）：以智能机器人身份向单聊或群聊发送 Markdown、图片、文件、语音、视频消息"],
    aliases=["企微·发消息", "企业微信·消息推送"],
    brief="经主人审批后以智能机器人身份向指定单聊或群聊发送企业微信消息。",
    timeout=60.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_message_send(
    ctx: RunContext[ToolContext],
    params_json: str,
) -> str:
    """经主人审批中心确认后向企业微信单聊或群聊发送消息（wecom-cli message aibot send）。

    调用前务必先调 ``wecom_message_action("aibot sessions list")`` 或 ``wecom_whoami()`` 获取真实 chat_id。
    params_json 需含 chat_id、msg_type（markdown/image/file/voice/video）及对应消息体。

    Args:
        ctx: 工具执行上下文
        params_json: 传给 message aibot send --json 的 JSON 对象字符串
    """
    group_block = _private_group_guard(ctx, "企业微信消息发送")
    if group_block is not None:
        return group_block
    params, err = _parse_params_json(params_json)
    if err or params is None:
        return err
    if not params:
        return "参数错误：params_json 不能为空，需包含 chat_id 与 msg_type。"
    bot_id, route_id = _bot_route_hints(ctx)
    try:
        service = get_cli_service(bot_id=bot_id, route_bot_id=route_id)
        res = await service.message_invoke("aibot send", params)
    except WeComCliError as exc:
        return f"消息发送失败：\n{exc}"
    return await _format_cli_result_async(res)


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信邮件只读查询：按关键词/发件人/未读状态搜索邮件列表、读取邮件正文与附件"],
    aliases=["企微·查邮件", "企业微信·读邮件"],
    brief="只读搜索与读取企业微信邮件正文及附件。",
    timeout=60.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_mail_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信邮件只读查询（wecom-cli mail）。

    支持只读 action：
    - ``search``：搜索或拉取邮件列表
    - ``get``：根据 encode_mail_id 读取邮件详情（正文、附件、内嵌图）

    发送、回复或转发邮件请改用带主人审批确认的 ``wecom_mail_send``。

    Args:
        ctx: 工具执行上下文
        action: 只读子命令（search / get）
        params_json: 传给 --json 的 JSON 对象字符串
    """
    if _normalize_action(action) == "send":
        return "⚠️ 发送/回复/转发企业微信邮件属于不可逆外发操作，请改用 `wecom_mail_send` 经主人审批中心确认后发送。"
    return await _run_domain_action(
        ctx,
        service_key="mail",
        domain_label="邮件",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.mail_invoke(act, pl),
        private_domain=True,
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    approval="master",
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信外发邮件（需主人审批）：发送、回复、转发企业微信邮件或发送日程会议邮件"],
    aliases=["企微·发邮件", "企业微信·发送邮件"],
    brief="经主人审批后发送、回复或转发企业微信邮件。",
    timeout=60.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_mail_send(
    ctx: RunContext[ToolContext],
    params_json: str,
) -> str:
    """经主人审批中心确认后发送、回复或转发企业微信邮件（wecom-cli mail send）。

    不确定字段时先调用 wecom_cli_schema(method_name="mail.send") 查看精确入参结构。

    Args:
        ctx: 工具执行上下文
        params_json: 传给 mail send --json 的 JSON 对象字符串
    """
    group_block = _private_group_guard(ctx, "邮件发送")
    if group_block is not None:
        return group_block
    params, err = _parse_params_json(params_json)
    if err or params is None:
        return err
    if not params:
        return "参数错误：params_json 不能为空。"
    bot_id, route_id = _bot_route_hints(ctx)
    try:
        service = get_cli_service(bot_id=bot_id, route_bot_id=route_id)
        res = await service.mail_send(params)
    except WeComCliError as exc:
        return f"邮件发送失败：\n{exc}"
    return await _format_cli_result_async(res)


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=[
        "企业微信文档：创建在线文档/思维导图/流程图、导入文件、按关键词搜索文档、读取/追加正文、重命名（覆写/改成员权限走审批）"
    ],
    aliases=["企微·查文档", "企微·写文档", "企微·文档管理", "企业微信·思维导图", "企业微信·流程图"],
    brief="创建、搜索、导入、读取与追加企业微信在线文档、脑图与流程图。",
    timeout=120.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_doc_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信文档服务（wecom-cli doc）。

    常规 action：
    - ``create`` / ``import`` / ``search`` / ``names update``
    - ``contents get`` / ``contents append`` / ``minds get`` / ``flowcharts pages list``
    高风险覆写或改权（``contents overwrite`` / ``members update`` / ``rules update``）
    默认需走 ``wecom_cli_invoke`` 审批。

    Args:
        ctx: 工具执行上下文
        action: doc 子命令路径，例如 "search"、"create"、"contents get"
        params_json: 传给 --json 的 JSON 对象字符串
    """
    return await _run_domain_action(
        ctx,
        service_key="doc",
        domain_label="文档",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.doc_invoke(act, pl),
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=[
        "企业微信在线表格（sheet）：创建/导入表格、工作簿与子表管理、单元格读写/批量写入/追加/查找替换、样式/边框/合并/筛选/公式计算"
    ],
    aliases=["企微·在线表格", "企微·读写表格", "企业微信·Excel表格"],
    brief="全量读写与管理企业微信在线表格（sheet）。",
    timeout=120.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_sheet_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信在线表格服务（wecom-cli sheet，覆盖全部 65+ 子命令）。

    常用 action：``create`` / ``get`` / ``workbook get`` / ``import`` /
    ``cells get`` / ``cells set`` / ``cells batchset`` / ``cells append`` / ``cells find`` / ``cells replace`` /
    ``ranges get`` / ``contents update`` / ``rows append`` / ``subsheets add`` / ``style set`` 等。
    删除/清空类操作默认需走 ``wecom_cli_invoke`` 审批。

    Args:
        ctx: 工具执行上下文
        action: sheet 子命令路径（空格或点号分隔），例如 "workbook get"、"cells get"
        params_json: 传给 --json 的 JSON 对象字符串
    """
    return await _run_domain_action(
        ctx,
        service_key="sheet",
        domain_label="在线表格",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.sheet_invoke(act, pl),
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=[
        "企业微信智能表格（smartsheet）：创建/导入智能表格、子表/字段/行记录/视图/图表读写、SQL 查询、附件上传下载"
    ],
    aliases=["企微·智能表格", "企微·多维表", "企业微信·SmartSheet"],
    brief="全量读写与管理企业微信智能表格（子表/字段/记录/视图/图表/SQL查询）。",
    timeout=120.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_smartsheet_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信智能表格服务（wecom-cli smartsheet，覆盖全部 27 个子命令）。

    支持 action：``create`` / ``get`` / ``import``、``sheets|fields|records|views|charts list|add|update``、
    ``records query``、``files upload|download``、``images upload``。删除类操作默认需走 ``wecom_cli_invoke`` 审批。

    Args:
        ctx: 工具执行上下文
        action: smartsheet 子命令路径，例如 "get"、"records list"、"records add"
        params_json: 传给 --json 的 JSON 对象字符串
    """
    return await _run_domain_action(
        ctx,
        service_key="smartsheet",
        domain_label="智能表格",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.smartsheet_invoke(act, pl),
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信智能文档（smartpage）：新建与导入 Markdown、读取/追加页面、查看内置数据库与上传下载附件"],
    aliases=["企微·智能文档", "企微·新建智能文档", "企业微信·SmartPage"],
    brief="创建、导入、读取与追加编辑企业微信智能文档（smartpage）。",
    timeout=120.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_smartpage_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信智能文档服务（wecom-cli smartpage，覆盖全部 11 个子命令）。

    支持 action：``create`` / ``import`` / ``pages get`` / ``pages append`` / ``pages update`` /
    ``databases get`` / ``files upload`` / ``files download`` / ``images upload``。
    覆写与块替换（``pages overwrite`` / ``blocks update``）默认需走 ``wecom_cli_invoke`` 审批。

    Args:
        ctx: 工具执行上下文
        action: smartpage 子命令路径，例如 "create"、"pages get"、"pages append"
        params_json: 传给 --json 的 JSON 对象字符串
    """
    return await _run_domain_action(
        ctx,
        service_key="smartpage",
        domain_label="智能文档",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.smartpage_invoke(act, pl),
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信在线 PPT（slide）：读取演示文稿元数据与页面形状、新增/JSX 生成幻灯片、读写设计契约、上传图片"],
    aliases=["企微·PPT", "企微·幻灯片", "企业微信·演示文稿"],
    brief="读取与编辑企业微信在线 PPT 演示文稿（slide）。",
    timeout=120.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_slide_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信在线 PPT 服务（wecom-cli slide，覆盖全部 8 个子命令）。

    支持 action：``get`` / ``pages get`` / ``pages add`` / ``pages addjsx`` /
    ``designs get`` / ``designs update`` / ``images upload``。
    删除页（``pages delete``）默认需走 ``wecom_cli_invoke`` 审批。

    Args:
        ctx: 工具执行上下文
        action: slide 子命令路径，例如 "get"、"pages get"、"pages add"
        params_json: 传给 --json 的 JSON 对象字符串
    """
    return await _run_domain_action(
        ctx,
        service_key="slide",
        domain_label="PPT",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.slide_invoke(act, pl),
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信待办（todo）：查询待办列表与详情、创建待办并设置截止时间与参与人、更新与完成待办"],
    aliases=["企微·待办", "企微·新建待办", "企业微信·待办事项"],
    brief="查询、创建、更新或完成企业微信待办事项（删除待办走审批）。",
    timeout=60.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_todo_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信待办服务（wecom-cli todo）。

    支持 action：``list`` / ``get`` / ``create`` / ``update`` / ``finish``。
    删除待办（``delete``）默认需走 ``wecom_cli_invoke`` 经主人审批中心确认。

    Args:
        ctx: 工具执行上下文
        action: todo 子命令（list / get / create / update / finish）
        params_json: 传给 --json 的 JSON 对象字符串
    """
    return await _run_domain_action(
        ctx,
        service_key="todo",
        domain_label="待办",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.todo_invoke(act, pl),
        private_domain=True,
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=[
        "企业微信日程（calendar）：按时间范围查询日程列表、按关键词搜索日程、查看详情、创建/更新日程、查询多人共同空闲时段"
    ],
    aliases=["企微·日程", "企微·日历", "企微·约日程", "企业微信·忙闲查询"],
    brief="查询、搜索、创建、更新企业微信日程或查询多人空闲时段（取消日程走审批）。",
    timeout=60.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_calendar_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信日程服务（wecom-cli calendar schedules）。

    支持 action：``list`` / ``search`` / ``get`` / ``create`` / ``update`` / ``free list``。
    取消日程（``cancel``）默认需走 ``wecom_cli_invoke`` 经主人审批中心确认。

    Args:
        ctx: 工具执行上下文
        action: 日程子命令（如 "list"、"search"、"create"、"free list"）
        params_json: 传给 --json 的 JSON 对象字符串
    """
    return await _run_domain_action(
        ctx,
        service_key="calendar",
        domain_label="日程",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.calendar_invoke(act, pl),
        private_domain=True,
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=[
        "企业微信微盘（disk）：列出最近浏览文件、按关键词/类型/空间搜索文件、读取文件元信息、上传下载文件、重命名文件、新建文件夹"
    ],
    aliases=["企微·微盘", "企微·网盘", "企业微信·文件管理"],
    brief="列出、搜索、读取、上传、下载、重命名企业微信微盘文件或新建文件夹。",
    timeout=180.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_disk_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信微盘服务（wecom-cli disk）。

    支持 action：``files list`` / ``files search`` / ``files get`` /
    ``files upload`` / ``files download`` / ``files rename`` / ``folders create``。

    Args:
        ctx: 工具执行上下文
        action: disk 子命令路径（如 "files list"、"files search"、"folders create"）
        params_json: 传给 --json 的 JSON 对象字符串
    """
    return await _run_domain_action(
        ctx,
        service_key="disk",
        domain_label="微盘",
        action=action,
        params_json=params_json,
        invoker=lambda svc, act, pl: svc.disk_invoke(act, pl),
        private_domain=True,
    )


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=["企业微信媒体素材（media）：将本地文件上传为 media_id 供消息/微盘使用，或根据 media_id 下载媒体文件到本地"],
    aliases=["企微·素材上传", "企微·素材下载", "企业微信·媒体文件"],
    brief="上传本地文件获取企业微信 media_id，或按 media_id 下载媒体文件。",
    timeout=180.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_media_action(
    ctx: RunContext[ToolContext],
    action: str,
    params_json: str = "{}",
) -> str:
    """执行企业微信素材服务（wecom-cli media）。

    支持 action：
    - ``upload``：传 {"file_path": "/path/to/file"}，可选 "type"（image/voice/video/file）
    - ``download``：传 {"media_id": "..."} 下载到本地

    Args:
        ctx: 工具执行上下文
        action: media 子命令（upload / download）
        params_json: 传给 --json 的 JSON 对象字符串
    """
    redirect = _write_approval_redirect("media", action)
    if redirect is not None:
        return redirect
    params, err = _parse_params_json(params_json)
    if err or params is None:
        return err
    bot_id, route_id = _bot_route_hints(ctx)
    try:
        service = get_cli_service(bot_id=bot_id, route_bot_id=route_id)
        norm = action.strip().lower()
        if norm == "download":
            media_id = str(params["media_id"]) if "media_id" in params else ""
            if not media_id:
                return "参数错误：download 必须提供 media_id"
            res = await service.media_download(media_id)
        elif norm == "upload":
            file_path = str(params["file_path"]) if "file_path" in params else ""
            if not file_path:
                return "参数错误：upload 必须提供 file_path"
            media_type = str(params["type"]) if "type" in params and isinstance(params["type"], str) else ""
            res = await service.media_upload(file_path, media_type=media_type)
        else:
            res = await service.invoke(["media", norm], params)
    except WeComCliError as exc:
        return f"素材操作失败：\n{exc}"
    return await _format_cli_result_async(res)


@ai_tools(
    category="common",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=[
        "查询 wecom-cli 全部服务目录与方法参数 JSON Schema（文档/表格/智能表格/智能文档/PPT/待办/日程/微盘/邮件/消息）"
    ],
    aliases=["企微·查命令结构", "企微·CLI Schema", "企业微信·参数查询"],
    brief="查询 wecom-cli 支持的全部命令列表，或查看指定方法的详细入参 Schema。",
    timeout=30.0,
    background=True,
    background_grace=5.0,
)
async def wecom_cli_schema(
    ctx: RunContext[ToolContext],
    method_name: str = "",
    service_filter: str = "",
) -> str:
    """查询 wecom-cli 服务目录或指定方法的精确参数 Schema。

    - 传入 ``method_name``（如 ``"todo.create"``、``"calendar.schedules.create"``、``"doc.search"``）：
      返回该方法的完整请求/响应 JSON Schema。
    - ``method_name`` 留空：返回所有可用服务与方法清单（可用 ``service_filter`` 按服务名过滤，如 ``"sheet"``）。

    Args:
        ctx: 工具执行上下文
        method_name: 点分隔方法名（留空则列出服务与方法摘要）
        service_filter: 可选服务名过滤（如 doc/sheet/smartsheet/smartpage/slide/todo/calendar/disk/mail/message）
    """
    bot_id, route_id = _bot_route_hints(ctx)
    try:
        service = get_cli_service(bot_id=bot_id, route_bot_id=route_id)
        if method_name.strip():
            res = await service.schema_get(method_name.strip())
            return await _format_cli_result_async(res)
        services = await service.schema_list()
    except WeComCliError as exc:
        return f"查询 Schema 失败：\n{exc}"

    filt = service_filter.strip().lower()
    lines: list[str] = []
    for svc in services:
        if filt and svc.name.lower() != filt:
            continue
        lines.append(f"## {svc.name}（{len(svc.methods)} 个方法）— {svc.description}")
        for m in svc.methods:
            short_desc = m.description.splitlines()[0][:100]
            lines.append(f"- `{m.name}`: {short_desc}")
    if not lines:
        return f"未找到匹配服务：{service_filter}"
    out = "\n".join(lines)
    if len(out) > _MAX_RESULT_CHARS:
        return f"{out[:_MAX_RESULT_CHARS]}\n…（已截断，请传 service_filter 缩小范围）"
    return out


@ai_tools(
    category="default",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    approval="master",
    skip_persist=True,
    capability_domain=_CAPABILITY_DOMAIN,
    covers=[
        "经主人审批调用任意 wecom-cli 高风险写/删/改权或扩展命令（文档覆写/成员改权/删待办/取消日程/meeting/contact）"
    ],
    aliases=["企微·通用CLI调用", "企微·高危审批执行", "企业微信·全量CLI"],
    brief="经主人审批后执行任意企业微信 wecom-cli 高风险写/删/改权或扩展命令。",
    timeout=180.0,
    background=True,
    background_grace=5.0,
    code_callable=False,
)
async def wecom_cli_invoke(
    ctx: RunContext[ToolContext],
    command_path: str,
    params_json: str = "{}",
    dry_run: bool = False,
    page_count: int = 0,
) -> str:
    """经主人审批中心确认后调用任意 wecom-cli 命令（全量兜底与高风险操作统一审批入口）。

    执行前建议先用 wecom_cli_schema 确认方法名和参数字段。

    Args:
        ctx: 工具执行上下文
        command_path: 空格或点号分隔的命令路径，如 "doc members update"、"todo delete"、"meeting list"
        params_json: 传给 --json 的 JSON 对象字符串，无参数命令可留空或传 "{}"
        dry_run: 为 True 时仅做本地校验并返回将发送的请求，不实际修改数据
        page_count: 大于 0 时启用游标自动分页并最多拉取指定页数
    """
    params, err = _parse_params_json(params_json)
    if err or params is None:
        return err
    bot_id, route_id = _bot_route_hints(ctx)
    try:
        service = get_cli_service(bot_id=bot_id, route_bot_id=route_id)
        payload = params if params else None
        res = await service.invoke(
            command_path,
            payload,
            dry_run=dry_run,
            page_count=page_count if page_count > 0 else None,
        )
    except WeComCliError as exc:
        return f"CLI 调用失败：\n{exc}"
    return await _format_cli_result_async(res)


ALL_WECOM_TOOL_NAMES: tuple[str, ...] = (
    "wecom_whoami",
    "wecom_message_action",
    "wecom_message_send",
    "wecom_mail_action",
    "wecom_mail_send",
    "wecom_doc_action",
    "wecom_sheet_action",
    "wecom_smartsheet_action",
    "wecom_smartpage_action",
    "wecom_slide_action",
    "wecom_todo_action",
    "wecom_calendar_action",
    "wecom_disk_action",
    "wecom_media_action",
    "wecom_cli_schema",
    "wecom_cli_invoke",
)
