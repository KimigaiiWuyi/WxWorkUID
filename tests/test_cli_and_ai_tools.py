"""wecom-cli 隔离客户端、错误解析、全业务门面与 WebUI i18n 契约测试。"""

from __future__ import annotations

import os
import ast
import sys
import json
from pathlib import Path

import pytest
from conftest import PLUGIN_ROOT, TEST_BOT_ID, TEST_SECRET

from WxWorkUID.wxwork_cli.client import WeComCliClient
from WxWorkUID.wxwork_cli.models import WeComCliError, parse_identity_context
from WxWorkUID.wxwork_cli.services import WeComCliService


def _create_fake_cli_script(tmp_path: Path) -> Path:
    """创建一个真实的独立可执行脚本，测试真实子进程、环境变量与参数传递。"""
    py_script = tmp_path / "fake_wecom_cli.py"
    py_script.write_text(
        """
import json, os, sys
from pathlib import Path

cfg_dir = Path(os.environ["WECOM_CLI_CONFIG_DIR"])
cfg_dir.mkdir(parents=True, exist_ok=True)
auth_file = cfg_dir / "authed.json"
args = sys.argv[1:]

if args == ["--version"]:
    print("wecom-cli 1.3.6 (test)")
    sys.exit(0)

if args == ["auth", "show", "--status"]:
    print("authorized" if auth_file.exists() else "unauthorized")
    sys.exit(0)

if len(args) >= 6 and args[:2] == ["auth", "init"] and "--bot-id" in args and "--secret" in args:
    bot_id = args[args.index("--bot-id") + 1]
    secret = args[args.index("--secret") + 1]
    auth_file.write_text(json.dumps({"bot_id": bot_id, "secret": secret}), encoding="utf-8")
    sys.stderr.write("初始化完成\\n")
    sys.exit(0)

if args == ["identity", "whoami"]:
    print(json.dumps({
        "security_notice": "<security_notice>notice</security_notice>",
        "extra_identity_context": (
            "<extra_identity_context>\\n"
            "机器人身份：\\n名字：测试企微助手\\nID：aib_test_bot_001\\n"
            "授权真人用户身份：\\n名字：测试用户A\\nID：wo_test_user_001\\n"
            "</extra_identity_context>"
        ),
    }, ensure_ascii=False))
    sys.exit(0)

if args[:2] == ["meeting", "list"]:
    print(json.dumps({
        "errcode": 850002,
        "errmsg": "no authorization",
        "help_message": "当前机器人未被授权「会议」使用权限\\n请前往后台授权",
    }, ensure_ascii=False))
    sys.exit(1)

if args[:2] == ["mail", "search"]:
    print(json.dumps({
        "result": "{}",
        "error": {
            "code": 680218,
            "message": "用户的邮箱处于禁用状态",
            "instruction": "请联系管理员激活账号",
        },
    }, ensure_ascii=False))
    sys.exit(1)

if args[:2] == ["schema", "list"]:
    print(json.dumps([
        {
            "name": "doc",
            "description": "文档服务",
            "skills": ["wecom-doc"],
            "methods": [{"name": "doc.search", "description": "搜索文档"}],
        },
        {
            "name": "todo",
            "description": "待办服务",
            "skills": ["wecom-todo"],
            "methods": [{"name": "todo.list", "description": "列出待办"}],
        },
    ], ensure_ascii=False))
    sys.exit(0)

payload = None
if "--json" in args:
    payload = json.loads(args[args.index("--json") + 1])

# 通用回显：验证所有服务路径与参数透传
print(json.dumps({
    "security_notice": "<security_notice>stripped</security_notice>",
    "extra_identity_context": "<extra_identity_context>stripped</extra_identity_context>",
    "echo_cmd": args[:4],
    "echo_payload": payload,
}, ensure_ascii=False))
""".strip(),
        encoding="utf-8",
    )

    if sys.platform == "win32":
        wrapper = tmp_path / "fake_wecom_cli.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return wrapper

    wrapper = tmp_path / "fake_wecom_cli.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
    os.chmod(wrapper, 0o755)
    return wrapper


@pytest.mark.asyncio
async def test_cli_client_isolated_auth_meta_stripping_and_error_envelopes(tmp_path: Path) -> None:
    fake_bin = _create_fake_cli_script(tmp_path)
    profile_dir = tmp_path / "isolated_profile"
    client = WeComCliClient(
        bot_id=TEST_BOT_ID,
        secret=TEST_SECRET,
        config_dir=profile_dir,
        binary_path=str(fake_bin),
    )
    service = WeComCliService(client)

    assert await service.auth_status() == "unauthorized"
    assert await service.ensure_authorized() is True
    assert (profile_dir / "authed.json").is_file()
    assert await service.auth_status() == "authorized"
    assert "1.3.6" in await service.version()

    # 身份解析
    ident = await service.whoami()
    assert ident.bot_name == "测试企微助手"
    assert ident.owner_name == "测试用户A"
    assert ident.owner_userid == "wo_test_user_001"
    assert "测试用户A" in ident.public_summary()
    assert "wo_test_user_001" not in ident.public_summary()

    # 850002 未授权必须原样保留 help_message
    meeting_res = await service.meeting_invoke("list", {"begin_time": "2026-01-01 00:00:00"})
    assert meeting_res.ok is False
    assert meeting_res.error is not None
    assert meeting_res.error.is_unauthorized is True
    assert "当前机器人未被授权「会议」使用权限" in meeting_res.error.format_user_message()

    # 680218 业务错误必须保留 message 与 instruction
    mail_res = await service.mail_search({"limit": 5})
    assert mail_res.ok is False
    with pytest.raises(WeComCliError) as exc_info:
        mail_res.require_ok()
    assert "请联系管理员激活账号" in str(exc_info.value)

    # Schema 列表解析
    schemas = await service.schema_list()
    assert [s.name for s in schemas] == ["doc", "todo"]

    # 全业务域命令路径验证 + security_notice/extra_identity_context 自动剥离
    domain_calls = [
        await service.message_sessions_list(),
        await service.doc_search({"keywords": ["周报"]}),
        await service.sheet_invoke("cells get", {"docid": "doc_1", "range": "A1:C5"}),
        await service.smartsheet_invoke("records list", {"docid": "ss_1"}),
        await service.smartpage_invoke("pages get", {"docid": "sp_1"}),
        await service.slide_invoke("pages get", {"docid": "sl_1"}),
        await service.todo_list({"limit": 10}),
        await service.calendar_invoke("free list", {"begin_time": "2026-01-01 09:00:00"}),
        await service.disk_files_list({"limit": 10}),
        await service.media_upload("/tmp/sample.txt"),
    ]
    for res in domain_calls:
        assert res.ok is True
        assert isinstance(res.data, dict)
        assert "security_notice" not in res.data
        assert "extra_identity_context" not in res.data
        assert "echo_cmd" in res.data


def test_parse_identity_context_handles_missing_fields() -> None:
    ident = parse_identity_context("")
    assert ident.bot_name == ""
    assert ident.owner_userid == ""


def test_ai_tools_have_docstrings_and_webui_locales_aligned() -> None:
    tools_file = PLUGIN_ROOT / "WxWorkUID" / "wxwork_agent" / "tools.py"
    tree = ast.parse(tools_file.read_text(encoding="utf-8"))
    found = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for dec in node.decorator_list:
                dec_src = ast.unparse(dec)
                if "ai_tools" in dec_src:
                    found += 1
                    assert ast.get_docstring(node), f"{node.name} 缺少 docstring"
                    assert "background=True" in dec_src, f"{node.name} 必须启用 background=True 以防阻塞主会话"
    assert found == 16

    locales_dir = PLUGIN_ROOT / "WxWorkUID" / "wxwork_web" / "web" / "locales"

    def _leaf_keys(obj: object, prefix: str = "") -> set[str]:
        if isinstance(obj, dict):
            out: set[str] = set()
            for k, v in obj.items():
                key = f"{prefix}.{k}" if prefix else str(k)
                out.update(_leaf_keys(v, key))
            return out
        return {prefix}

    zh = _leaf_keys(json.loads((locales_dir / "zh-CN.json").read_text(encoding="utf-8")))
    en = _leaf_keys(json.loads((locales_dir / "en-US.json").read_text(encoding="utf-8")))
    ja = _leaf_keys(json.loads((locales_dir / "ja-JP.json").read_text(encoding="utf-8")))
    assert zh == en == ja
