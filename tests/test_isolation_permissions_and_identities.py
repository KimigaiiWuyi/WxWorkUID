"""独立进程隔离兼容、WS 核心桥接、AI 权限与审批闸、成员昵称与群名自动补全测试。"""

from __future__ import annotations

import os
import ast
import time
import asyncio
from pathlib import Path

import pytest
import msgspec
from conftest import PLUGIN_ROOT, TEST_BOT_ID, TEST_SECRET, TEST_USER_ID, TEST_GROUP_ID
from pydantic_ai import RunContext
from pydantic_ai.usage import RunUsage
from pydantic_ai.models.test import TestModel
from websockets.asyncio.server import ServerConnection, serve

from gsuid_core.config import core_config
from gsuid_core.models import Event, Message, MessageSend, MessageReceive
from gsuid_core.ai_core.models import ToolContext
from WxWorkUID.wxwork_cli.client import WeComCliClient
from WxWorkUID.wxwork_cli.models import WeComCliError, WeComIdentity
from gsuid_core.ai_core.tool_risk import check_high_risk_operator
from WxWorkUID.wxwork_agent.tools import (
    ALL_WECOM_TOOL_NAMES,
    wecom_whoami,
    wecom_doc_action,
    wecom_disk_action,
    wecom_mail_action,
    wecom_todo_action,
    wecom_message_action,
    is_destructive_action,
    wecom_calendar_action,
)
from WxWorkUID.wxwork_cli.security import (
    UnsafePathError,
    redact_cli_argv,
    redact_url_tokens,
    is_blocked_metadata_url,
    validate_safe_host_file,
    cleanup_expired_temp_paths,
)
from WxWorkUID.wxwork_adapter.inbound import (
    InboundContext,
    callbacks_to_receive,
    template_card_event_to_receive,
)
from WxWorkUID.wxwork_protocol.models import parse_event_body, parse_message_body
from WxWorkUID.wxwork_adapter.core_bridge import CoreBridge, resolve_core_ws_url
from WxWorkUID.wxwork_adapter.identity_cache import IdentityDirectory
from gsuid_core.runtime_bridge.isolation_check import check_all_plugins_isolation


@pytest.mark.asyncio
async def test_wxworkuid_passes_core_isolation_check_compatible_and_core_bridge_ws_roundtrip() -> None:
    reports = check_all_plugins_isolation()
    assert "WxWorkUID" in reports
    report = reports["WxWorkUID"]
    assert report["verdict"] == "COMPATIBLE", report["diagnostics"]
    assert report["can_isolate"] is True
    assert report["can_hot_switch_without_restart"] is True
    assert report["diagnostics"] == []

    # URL 解析：自定义模板与通配地址归一
    custom_url = resolve_core_ws_url("WxWorkTest", override_url="ws://127.0.0.1:9876/ws/{bot_id}")
    assert custom_url.startswith("ws://127.0.0.1:9876/ws/WxWorkTest")

    # 真实 loopback WS 二进制帧双向收发验证
    server_received: list[MessageReceive] = []
    client_received: list[MessageSend] = []
    server_got_msg = asyncio.Event()
    client_got_send = asyncio.Event()
    server_seen_path = ""

    async def core_ws_server(conn: ServerConnection) -> None:
        nonlocal server_seen_path
        server_seen_path = conn.request.path if conn.request is not None else ""
        outbound = msgspec.json.encode(
            MessageSend(
                bot_id="wxwork",
                bot_self_id=TEST_BOT_ID,
                target_type="group",
                target_id=TEST_GROUP_ID,
                content=[Message("text", "核心下行测试帧")],
            )
        )
        await conn.send(outbound)
        async for raw in conn:
            assert isinstance(raw, bytes)
            server_received.append(msgspec.json.decode(raw, type=MessageReceive))
            server_got_msg.set()

    async with serve(core_ws_server, "127.0.0.1", 0, max_size=2**26) as server:
        sock = next(iter(server.sockets))
        port = sock.getsockname()[1]

        bridge = CoreBridge("WxWorkIso", ws_url_override=f"ws://127.0.0.1:{port}/ws/{{bot_id}}")

        async def on_send(payload: bytes) -> None:
            client_received.append(msgspec.json.decode(payload, type=MessageSend))
            client_got_send.set()

        handle = await bridge.attach(on_send)
        await asyncio.wait_for(client_got_send.wait(), timeout=5.0)
        assert bridge.connected is True
        assert server_seen_path.startswith("/ws/WxWorkIso")

        inbound_msg = MessageReceive(
            bot_id="wxwork",
            bot_self_id=TEST_BOT_ID,
            msg_id="m_iso_1",
            user_type="direct",
            user_id=TEST_USER_ID,
            sender={"user_id": TEST_USER_ID, "nickname": "测试用户A"},
            user_pm=6,
            content=[Message("text", "隔离进程消息")],
        )
        await bridge.push(inbound_msg)
        await asyncio.wait_for(server_got_msg.wait(), timeout=5.0)

        assert len(client_received) == 1
        assert client_received[0].content is not None
        assert client_received[0].content[0].data == "核心下行测试帧"
        assert len(server_received) == 1
        assert server_received[0].msg_id == "m_iso_1"
        assert server_received[0].sender["nickname"] == "测试用户A"

        await bridge.detach(handle)
        assert bridge.attached is False
        assert bridge.connected is False


@pytest.mark.asyncio
async def test_ai_tools_strict_master_visibility_approval_gates_and_destructive_redirects() -> None:
    tools_file = PLUGIN_ROOT / "WxWorkUID" / "wxwork_agent" / "tools.py"
    tree = ast.parse(tools_file.read_text(encoding="utf-8"))
    found_tools: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for dec in node.decorator_list:
                dec_src = ast.unparse(dec)
                if "ai_tools" in dec_src:
                    found_tools[node.name] = dec_src
                    assert "visible_when=visible_to_master_operator" in dec_src, node.name
                    assert "check_func=check_high_risk_operator" in dec_src, node.name
                    assert "background=True" in dec_src, node.name

    assert set(found_tools.keys()) == set(ALL_WECOM_TOOL_NAMES)
    assert len(found_tools) == 16
    for approval_tool in ("wecom_message_send", "wecom_mail_send", "wecom_cli_invoke"):
        assert "approval='master'" in found_tools[approval_tool] or 'approval="master"' in found_tools[approval_tool]

    agent_src = (PLUGIN_ROOT / "WxWorkUID" / "wxwork_agent" / "agent.py").read_text(encoding="utf-8")
    assert "master_only=True" in agent_src

    # 伪造 user_pm=0 但不在 masters 名单里的事件必须被 check_high_risk_operator 拒绝
    orig_masters = core_config.get_config("masters")
    try:
        core_config.set_config("masters", ["master_real_001"])
        spoofed_ev = Event(
            bot_id="wxwork",
            bot_self_id=TEST_BOT_ID,
            msg_id="m_spoof",
            user_type="group",
            group_id=TEST_GROUP_ID,
            user_id="non_master_002",
            user_pm=0,
        )
        ok_spoof, _ = check_high_risk_operator(spoofed_ev)
        assert ok_spoof is False

        master_ev = Event(
            bot_id="wxwork",
            bot_self_id=TEST_BOT_ID,
            msg_id="m_master",
            user_type="direct",
            user_id="master_real_001",
            user_pm=0,
        )
        ok_master, _ = check_high_risk_operator(master_ev)
        assert ok_master is True

        # 非主人直接调用包装后的工具会被装饰器 check_high_risk_operator 硬拦截
        spoofed_ctx: RunContext[ToolContext] = RunContext(
            deps=ToolContext(ev=spoofed_ev),
            model=TestModel(),
            usage=RunUsage(),
        )
        blocked_reply = await wecom_message_action(spoofed_ctx, "aibot sessions list", "{}")
        assert "仅主人可执行" in str(blocked_reply)

        # 主人调用外发/高危动作时，重定向到带 approval="master" 的专用工具
        master_ctx: RunContext[ToolContext] = RunContext(
            deps=ToolContext(ev=master_ev),
            model=TestModel(),
            usage=RunUsage(),
        )
        msg_redirect = await wecom_message_action(master_ctx, "aibot send", "{}")
        assert "wecom_message_send" in str(msg_redirect)
        mail_redirect = await wecom_mail_action(master_ctx, "send", "{}")
        assert "wecom_mail_send" in str(mail_redirect)
        doc_redirect = await wecom_doc_action(master_ctx, "members update", "{}")
        assert "wecom_cli_invoke" in str(doc_redirect)
        todo_redirect = await wecom_todo_action(master_ctx, "delete", "{}")
        assert "wecom_cli_invoke" in str(todo_redirect)
        cal_redirect = await wecom_calendar_action(master_ctx, "cancel", "{}")
        assert "wecom_cli_invoke" in str(cal_redirect)
    finally:
        core_config.set_config("masters", orig_masters)

    assert is_destructive_action("doc", "members update") is True
    assert is_destructive_action("doc", "contents overwrite") is True
    assert is_destructive_action("doc", "contents get") is False
    assert is_destructive_action("todo", "delete") is True
    assert is_destructive_action("calendar", "cancel") is True
    assert is_destructive_action("smartsheet", "records delete") is True
    assert is_destructive_action("smartsheet", "records list") is False


@pytest.mark.asyncio
async def test_identity_directory_resolution_priority_inbound_enrichment_and_master_snapshot() -> None:
    directory = IdentityDirectory()
    directory.update_from_whoami(
        WeComIdentity(
            bot_name="测试企微助手",
            bot_id=TEST_BOT_ID,
            owner_name="授权测试人",
            owner_userid="wo_owner_001",
            raw_context="",
        )
    )
    updated = directory.update_from_sessions(
        {
            "sessions": [
                {"chat_id": "wo_peer_002", "chat_name": "同事乙", "chat_type": "single"},
                {"chat_id": TEST_GROUP_ID, "chat_name": "研发协作测试群", "chat_type": "group"},
            ]
        }
    )
    assert updated == 2

    manual_aliases = {
        "wo_peer_002": "手动覆盖名",
        "wo_manual_003": "同事丙",
    }
    assert directory.resolve_user_name("wo_peer_002", manual_aliases) == ("手动覆盖名", "alias")
    assert directory.resolve_user_name("wo_owner_001", manual_aliases) == ("授权测试人", "whoami")
    assert directory.resolve_user_name("wo_peer_002", {}) == ("同事乙", "session")
    assert directory.resolve_user_name("wo_unknown_999", manual_aliases) == ("wo_unknown_999", "userid")
    assert directory.resolve_group_name(TEST_GROUP_ID, manual_aliases) == "研发协作测试群"
    assert directory.resolve_group_name(TEST_GROUP_ID, {TEST_GROUP_ID: "自定义群名"}) == "自定义群名"

    directory.record_seen("wo_owner_001", chat_type="group", chat_id=TEST_GROUP_ID)
    directory.record_seen("wo_peer_002", chat_type="single", chat_id="")
    snap = directory.snapshot(manual_aliases=manual_aliases, masters=frozenset({"wo_owner_001"}))
    assert snap["owner_userid"] == "wo_owner_001"
    assert snap["owner_in_masters"] is True
    assert snap["cached_users_count"] == 1
    assert snap["cached_groups_count"] == 1
    recent = snap["recent_users"]
    assert isinstance(recent, list) and len(recent) == 2

    # 验证入站消息与模板卡片事件自动写入 sender["nickname"] 与 sender["group_name"]
    ctx = InboundContext(
        platform_bot_id="wxwork",
        bot_self_id=TEST_BOT_ID,
        forward_template_card_click=True,
        blacklist=frozenset(),
        resolve_user_name=lambda uid: directory.resolve_user_name(uid, manual_aliases)[0],
        resolve_group_name=lambda cid: directory.resolve_group_name(cid, manual_aliases),
    )
    msg_body = parse_message_body(
        {
            "msgid": "m_ident_1",
            "aibotid": TEST_BOT_ID,
            "chatid": TEST_GROUP_ID,
            "chattype": "group",
            "from": {"userid": "wo_owner_001"},
            "msgtype": "text",
            "text": {"content": "@测试助手 你好"},
        }
    )
    recv = await callbacks_to_receive([("req_id_1", msg_body)], ctx)
    assert recv is not None
    assert recv.sender["nickname"] == "授权测试人"
    assert recv.sender["group_name"] == "研发协作测试群"

    card_body = parse_event_body(
        {
            "msgid": "evt_ident_1",
            "aibotid": TEST_BOT_ID,
            "chatid": TEST_GROUP_ID,
            "chattype": "group",
            "from": {"userid": "wo_peer_002"},
            "msgtype": "event",
            "event": {
                "eventtype": "template_card_event",
                "template_card_event": {"card_type": "button_interaction", "event_key": "wxwork状态", "task_id": "t1"},
            },
        }
    )
    card_recv = template_card_event_to_receive(card_body, ctx)
    assert card_recv is not None
    assert card_recv.sender["nickname"] == "手动覆盖名"
    assert card_recv.sender["group_name"] == "研发协作测试群"


@pytest.mark.asyncio
async def test_wxworkuid_boots_and_unmounts_cleanly_in_real_isolated_worker() -> None:
    """端到端回归：在真实 PluginSupervisor 独立子进程中拉起 WxWorkUID 并校验全量目录与优雅停机。"""
    from gsuid_core.runtime_bridge.supervisor import PluginSupervisor

    sup = PluginSupervisor()
    await sup.ensure_started()
    try:
        rec = await sup.start_worker("WxWorkUID", run_start_hooks=True)
        assert rec.state == "running"
        cat = rec.catalog
        assert cat is not None
        assert len(cat.svs) == 1
        assert sum(len(sv.triggers) for sv in cat.svs) == 5
        assert len(cat.tools) == 16
        assert {tool.visible_rule for tool in cat.tools} == {"master_operator"}
        assert sorted(tool.name for tool in cat.tools if tool.approval == "master") == [
            "wecom_cli_invoke",
            "wecom_mail_send",
            "wecom_message_send",
        ]
        assert [(node.node_id, node.master_only) for node in cat.agent_nodes] == [("wxwork_agent", True)]
        assert len(cat.skills) == 1
    finally:
        await sup.shutdown_all()


def test_runtime_security_path_guard_redaction_and_ttl_cleanup(tmp_path: Path) -> None:
    # 1. 敏感文件与目录上传守卫 + 白名单目录校验
    safe_note = tmp_path / "workspace" / "summary.txt"
    safe_note.parent.mkdir(parents=True, exist_ok=True)
    safe_note.write_text("ok", encoding="utf-8")
    assert validate_safe_host_file(safe_note) == safe_note.resolve()

    blocked_samples = [
        tmp_path / "config.json",
        tmp_path / "core_config.json",
        tmp_path / "demo_config.json",
        tmp_path / ".env",
        tmp_path / ".env.local",
        tmp_path / "app.db",
        tmp_path / "tls.pem",
        tmp_path / "cli_profiles" / "bot_x" / "credentials.enc",
        tmp_path / "logs" / "runtime.txt",
        tmp_path / ".ssh" / "id_rsa",
    ]
    for bad in blocked_samples:
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("secret", encoding="utf-8")
        with pytest.raises(UnsafePathError):
            validate_safe_host_file(bad)

    outside = tmp_path / "other" / "note.txt"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("x", encoding="utf-8")
    with pytest.raises(UnsafePathError):
        validate_safe_host_file(outside, allowed_roots=(safe_note.parent,))
    assert validate_safe_host_file(safe_note, allowed_roots=(safe_note.parent,)) == safe_note.resolve()

    # 2. --secret 与 WS_TOKEN 脱敏 + 云元数据 SSRF 阻断
    redacted = redact_cli_argv(["auth", "init", "--bot-id", TEST_BOT_ID, "--secret", "top_secret_val"])
    assert redacted == ("auth", "init", "--bot-id", TEST_BOT_ID, "--secret", "***")
    assert redact_cli_argv(["--secret=abc123"]) == ("--secret=***",)
    assert "real_tok" not in redact_url_tokens("ws://127.0.0.1:8765/ws/WxWork?token=real_tok&foo=1")
    assert "tok_xyz" not in redact_url_tokens("Authorization: Bearer tok_xyz")
    assert is_blocked_metadata_url("http://169.254.169.254/latest/meta-data/") is True
    assert is_blocked_metadata_url("http://127.0.0.1:8765/pic.png") is False

    # 3. 临时下载与媒体缓存 TTL 自动清理
    dl_root = tmp_path / "ttl_dl"
    old_sub = dl_root / "dl_old"
    fresh_sub = dl_root / "dl_fresh"
    old_sub.mkdir(parents=True, exist_ok=True)
    fresh_sub.mkdir(parents=True, exist_ok=True)
    (old_sub / "a.bin").write_bytes(b"123")
    (fresh_sub / "b.bin").write_bytes(b"456")
    old_ts = time.time() - 48 * 3600
    os.utime(old_sub, (old_ts, old_ts))
    removed = cleanup_expired_temp_paths((dl_root,), max_age_hours=24)
    assert removed == 1
    assert not old_sub.exists()
    assert fresh_sub.is_dir()


@pytest.mark.asyncio
async def test_runtime_security_client_blocks_unsafe_upload_and_private_domains_blocked_in_group(
    tmp_path: Path,
) -> None:
    # WeComCliClient 在拉起子进程前直接拦截敏感路径上传（893006）
    client = WeComCliClient(
        bot_id=TEST_BOT_ID,
        secret=TEST_SECRET,
        config_dir=tmp_path / "prof",
        binary_path="/nonexistent/wecom-cli",
    )
    with pytest.raises(WeComCliError) as exc_info:
        await client.call(["media", "upload"], {"file_path": str(tmp_path / "config.json")}, require_auth=False)
    assert exc_info.value.detail.code == 893006

    # 全部隐私域工具均设 skip_persist=True
    tools_src = (PLUGIN_ROOT / "WxWorkUID" / "wxwork_agent" / "tools.py").read_text(encoding="utf-8")
    tree = ast.parse(tools_src)
    skip_persist_tools: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for dec in node.decorator_list:
                dec_s = ast.unparse(dec)
                if "ai_tools" in dec_s and "skip_persist=True" in dec_s:
                    skip_persist_tools.add(node.name)
    assert {
        "wecom_whoami",
        "wecom_message_action",
        "wecom_message_send",
        "wecom_mail_action",
        "wecom_mail_send",
        "wecom_todo_action",
        "wecom_calendar_action",
        "wecom_disk_action",
        "wecom_cli_invoke",
    }.issubset(skip_persist_tools)

    # 主人在多人群聊调用私密域默认被阻断，防旁观者泄露
    orig_masters = core_config.get_config("masters")
    try:
        core_config.set_config("masters", ["master_real_001"])
        group_master_ev = Event(
            bot_id="wxwork",
            bot_self_id=TEST_BOT_ID,
            msg_id="m_grp_priv",
            user_type="group",
            group_id=TEST_GROUP_ID,
            user_id="master_real_001",
            user_pm=0,
        )
        group_ctx: RunContext[ToolContext] = RunContext(
            deps=ToolContext(ev=group_master_ev),
            model=TestModel(),
            usage=RunUsage(),
        )
        for priv_res in (
            await wecom_whoami(group_ctx),
            await wecom_mail_action(group_ctx, "search", "{}"),
            await wecom_todo_action(group_ctx, "list", "{}"),
            await wecom_calendar_action(group_ctx, "list", "{}"),
            await wecom_disk_action(group_ctx, "files list", "{}"),
            await wecom_message_action(group_ctx, "aibot sessions list", "{}"),
        ):
            assert "默认禁止在群聊中执行" in str(priv_res)
    finally:
        core_config.set_config("masters", orig_masters)
