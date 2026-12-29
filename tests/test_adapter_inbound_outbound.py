"""入站转换、智能助理聚合、出站下发、三态媒体与控制回执契约测试。"""

from __future__ import annotations

import io
import base64
import asyncio
from pathlib import Path
from dataclasses import field, dataclass

import pytest
import msgspec
from PIL import Image
from aiohttp import web
from conftest import TEST_BOT_ID, TEST_SECRET, TEST_USER_ID, TEST_GROUP_ID
from cryptography.hazmat.primitives.ciphers import Cipher, modes, algorithms

from gsuid_core.models import Message, MessageSend, MessageReceive
from gsuid_core.message_models import Button
from WxWorkUID.wxwork_config.config import BotSettings
from WxWorkUID.wxwork_adapter.inbound import (
    InboundContext,
    callbacks_to_receive,
    template_card_event_to_receive,
)
from WxWorkUID.wxwork_protocol.models import (
    MediaType,
    WsHeaders,
    JsonObject,
    WsResponse,
    WsResponseError,
    MediaUploadResult,
    MessageCallbackBody,
    parse_event_body,
    parse_message_body,
)
from WxWorkUID.wxwork_adapter.outbound import OutboundSender
from WxWorkUID.wxwork_adapter.context_store import (
    MsgDeduplicator,
    ReplyContextStore,
    AssistantCallAggregator,
)


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(64, 158, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _encrypt(aeskey: str, data: bytes) -> bytes:
    key = aeskey.encode("utf-8")
    pad_len = 32 - (len(data) % 32)
    padded = data + bytes([pad_len] * pad_len)
    enc = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return enc.update(padded) + enc.finalize()


@dataclass
class _StubWsClient:
    connected: bool = True
    fail_respond: bool = False
    calls: list[tuple[str, JsonObject]] = field(default_factory=list)
    uploads: list[tuple[MediaType, str, int]] = field(default_factory=list)

    async def respond_markdown(
        self,
        req_id: str,
        content: str,
        *,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        if self.fail_respond:
            raise WsResponseError("aibot_respond_msg", 40001, "expired req_id", req_id)
        self.calls.append(("respond_markdown", {"req_id": req_id, "content": content, "to_ai": to_ai_assistant}))
        return WsResponse(headers=WsHeaders(req_id=req_id))

    async def respond_stream(
        self,
        req_id: str,
        stream_id: str,
        content: str,
        *,
        finish: bool = True,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        self.calls.append(
            ("respond_stream", {"req_id": req_id, "stream_id": stream_id, "content": content, "finish": finish})
        )
        return WsResponse(headers=WsHeaders(req_id=req_id))

    async def respond_media(
        self,
        req_id: str,
        media_type: MediaType,
        media_id: str,
        *,
        title: str = "",
        description: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        self.calls.append(("respond_media", {"req_id": req_id, "media_type": media_type, "media_id": media_id}))
        return WsResponse(headers=WsHeaders(req_id=req_id))

    async def respond_template_card(self, req_id: str, card: JsonObject) -> WsResponse:
        self.calls.append(("respond_template_card", {"req_id": req_id, "card": card}))
        return WsResponse(headers=WsHeaders(req_id=req_id))

    async def send_proactive_markdown(
        self,
        chatid: str,
        chat_type: int,
        content: str,
        *,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        self.calls.append(("send_proactive_markdown", {"chatid": chatid, "chat_type": chat_type, "content": content}))
        return WsResponse(headers=WsHeaders(req_id="proactive_req_1"))

    async def send_proactive_media(
        self,
        chatid: str,
        chat_type: int,
        media_type: MediaType,
        media_id: str,
        *,
        title: str = "",
        description: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        self.calls.append(
            (
                "send_proactive_media",
                {"chatid": chatid, "chat_type": chat_type, "media_type": media_type, "media_id": media_id},
            )
        )
        return WsResponse(headers=WsHeaders(req_id="proactive_media_1"))

    async def send_proactive_template_card(self, chatid: str, chat_type: int, card: JsonObject) -> WsResponse:
        self.calls.append(("send_proactive_template_card", {"chatid": chatid, "chat_type": chat_type, "card": card}))
        return WsResponse(headers=WsHeaders(req_id="proactive_card_1"))

    async def upload_media(self, media_type: MediaType, filename: str, data: bytes) -> MediaUploadResult:
        self.uploads.append((media_type, filename, len(data)))
        return MediaUploadResult(media_type=media_type, media_id=f"mid_{len(self.uploads)}")


def _make_settings(*, stream_enabled: bool = False) -> BotSettings:
    return BotSettings(
        name="测试企微机器人",
        enable=True,
        bot_id=TEST_BOT_ID,
        secret=TEST_SECRET,
        route_bot_id="WxWorkTest",
        platform_bot_id="wxwork",
        ws_url="wss://openws.work.weixin.qq.com",
        welcome_text="",
        stream_enabled=stream_enabled,
        enable_cli=False,
        heartbeat_interval=30,
        reconnect_interval=5,
        max_reconnect=0,
        reconnect_on_kicked=False,
        forward_template_card_click=True,
    )


@pytest.mark.asyncio
async def test_inbound_group_text_preserves_command_prefix_and_adds_at() -> None:
    body = parse_message_body(
        {
            "msgid": "msg_grp_1",
            "aibotid": TEST_BOT_ID,
            "chatid": TEST_GROUP_ID,
            "chattype": "group",
            "from": {"userid": TEST_USER_ID},
            "msgtype": "text",
            "text": {"content": "@测试助手 #帮助"},
        }
    )
    ctx = InboundContext("wxwork", TEST_BOT_ID, True, frozenset())
    recv = await callbacks_to_receive([("req_1", body)], ctx)
    assert recv is not None
    assert recv.user_type == "group"
    assert recv.group_id == TEST_GROUP_ID
    assert recv.user_pm == 6
    assert recv.content[0] == Message("at", TEST_BOT_ID)
    assert recv.content[1] == Message("text", "#帮助")


@pytest.mark.asyncio
async def test_inbound_encrypted_quote_and_mixed_media() -> None:
    aeskey = "abcdef0123456789abcdef0123456789"
    png_bytes = _make_png_bytes()
    encrypted = _encrypt(aeskey, png_bytes)

    async def handle_img(request: web.Request) -> web.Response:
        return web.Response(body=encrypted, headers={"Content-Disposition": 'attachment; filename="shot.png"'})

    app = web.Application()
    app.router.add_get("/img", handle_img)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert isinstance(site._server, asyncio.Server)
    port = site._server.sockets[0].getsockname()[1]

    try:
        body = parse_message_body(
            {
                "msgid": "msg_mix_1",
                "aibotid": TEST_BOT_ID,
                "chattype": "single",
                "from": {"userid": TEST_USER_ID},
                "msgtype": "mixed",
                "mixed": {
                    "msg_item": [
                        {"msgtype": "text", "text": {"content": "看下这张图"}},
                        {"msgtype": "image", "image": {"url": f"http://127.0.0.1:{port}/img", "aeskey": aeskey}},
                    ]
                },
                "quote": {
                    "msgtype": "text",
                    "text": {"content": "被引用的测试原文"},
                },
            }
        )
        ctx = InboundContext("wxwork", TEST_BOT_ID, True, frozenset())
        recv = await callbacks_to_receive([("req_mix", body)], ctx)
        assert recv is not None
        assert recv.user_type == "direct"
        types = [seg.type for seg in recv.content]
        assert types == ["text", "image", "reply"]
        img_data = str(recv.content[1].data)
        assert img_data.startswith("base64://")
        assert base64.b64decode(img_data[len("base64://") :]) == png_bytes
        assert recv.content[2].data == "被引用的测试原文"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_assistant_aggregator_orders_out_of_order_sub_messages() -> None:
    agg = AssistantCallAggregator(timeout=2.0)
    q: asyncio.Queue[list[tuple[str, MessageCallbackBody]]] = asyncio.Queue()

    part2 = parse_message_body(
        {
            "msgid": "m2",
            "aibotid": TEST_BOT_ID,
            "chatid": TEST_GROUP_ID,
            "chattype": "group",
            "from": {"userid": TEST_USER_ID},
            "msgtype": "text",
            "text": {"content": "第二段"},
            "compat_info": {
                "source": "ai_assistant",
                "from_ai_assistant": {"task_id": "task_xyz", "sub_id": 2, "total_sub_count": 2},
            },
        }
    )
    part1 = parse_message_body(
        {
            "msgid": "m1",
            "aibotid": TEST_BOT_ID,
            "chatid": TEST_GROUP_ID,
            "chattype": "group",
            "from": {"userid": TEST_USER_ID},
            "msgtype": "text",
            "text": {"content": "第一段"},
            "compat_info": {
                "source": "ai_assistant",
                "from_ai_assistant": {"task_id": "task_xyz", "sub_id": 1, "total_sub_count": 2},
            },
        }
    )

    assert agg.push("req_2", part2, q) is None
    ready = agg.push("req_1", part1, q)
    assert ready is not None
    assert [b.msgid for _, b in ready] == ["m1", "m2"]


def test_dedup_and_template_card_event_conversion() -> None:
    dedup = MsgDeduplicator(max_size=128)
    assert dedup.seen_or_mark("dup_1") is False
    assert dedup.seen_or_mark("dup_1") is True

    evt = parse_event_body(
        {
            "msgid": "evt_card_1",
            "aibotid": TEST_BOT_ID,
            "chatid": TEST_GROUP_ID,
            "chattype": "group",
            "from": {"userid": TEST_USER_ID},
            "msgtype": "event",
            "event": {
                "eventtype": "template_card_event",
                "template_card_event": {
                    "card_type": "button_interaction",
                    "event_key": "wxwork状态",
                    "task_id": "t1",
                },
            },
        }
    )
    ctx = InboundContext("wxwork", TEST_BOT_ID, True, frozenset())
    recv = template_card_event_to_receive(evt, ctx)
    assert recv is not None
    assert recv.content == [Message("at", TEST_BOT_ID), Message("text", "wxwork状态")]


@pytest.mark.asyncio
async def test_outbound_log_control_echo_three_image_schemes_fallback_and_buttons(tmp_path: Path) -> None:
    stub_ws = _StubWsClient()
    receipts: list[MessageReceive] = []

    async def push_core(msg: MessageReceive) -> None:
        receipts.append(msg)

    contexts = ReplyContextStore()
    contexts.remember(
        req_id="in_req_1",
        msg_id="in_msg_1",
        chat_id=TEST_GROUP_ID,
        chat_type="group",
        user_id=TEST_USER_ID,
    )
    sender = OutboundSender(
        get_ws=lambda: stub_ws,
        push_core=push_core,
        contexts=contexts,
        settings=_make_settings(stream_enabled=False),
    )

    # 1. log_ 包绝不能外发到聊天
    log_frame = msgspec.json.encode(
        MessageSend(
            bot_id="WxWorkTest",
            bot_self_id=TEST_BOT_ID,
            target_type="group",
            target_id=TEST_GROUP_ID,
            content=[Message("log_INFO", "内部日志不应外发")],
        )
    )
    await sender.dispatch(log_frame)
    assert not stub_ws.calls

    # 2. 控制包短路并按协议返回 __send_error__ 回执
    ctrl_frame = msgspec.json.encode(
        MessageSend(
            bot_id="wxwork",
            bot_self_id=TEST_BOT_ID,
            target_type="group",
            target_id=TEST_GROUP_ID,
            echo="echo_ctrl_1",
            content=[Message("excute_ban_user", {"user_id": TEST_USER_ID, "group_id": TEST_GROUP_ID, "duration": 60})],
        )
    )
    await sender.dispatch(ctrl_frame)
    assert not stub_ws.calls
    assert len(receipts) == 1
    assert receipts[0].content[0].type == "recall_message_id"
    assert isinstance(receipts[0].content[0].data, dict)
    assert receipts[0].content[0].data["echo"] == "echo_ctrl_1"
    assert str(receipts[0].content[0].data["id"]).startswith("__send_error__:")

    # 3. 三态图片（base64://、file://、link://）+ 按钮卡片 + node 扁平展开 + echo 回执
    png_bytes = _make_png_bytes()
    local_img = tmp_path / "local_pic.png"
    local_img.write_bytes(png_bytes)

    async def serve_png(request: web.Request) -> web.Response:
        return web.Response(body=png_bytes, content_type="image/png")

    app = web.Application()
    app.router.add_get("/pic.png", serve_png)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert isinstance(site._server, asyncio.Server)
    port = site._server.sockets[0].getsockname()[1]

    try:
        b64_img = base64.b64encode(png_bytes).decode("ascii")
        rich_frame = msgspec.json.encode(
            MessageSend(
                bot_id="wxwork",
                bot_self_id=TEST_BOT_ID,
                msg_id="in_msg_1",
                target_type="group",
                target_id=TEST_GROUP_ID,
                echo="echo_rich_1",
                content=[
                    Message("image", f"base64://{b64_img}"),
                    Message("image", f"file://{local_img}"),
                    Message("image", f"link://http://127.0.0.1:{port}/pic.png"),
                    Message("node", [Message("text", "转发条目一"), Message("text", "转发条目二")]),
                    Message("buttons", [Button("刷新", "wxwork状态")]),
                ],
            )
        )
        await sender.dispatch(rich_frame)
        assert len(stub_ws.uploads) == 3
        assert all(kind == "image" for kind, _, _ in stub_ws.uploads)
        call_names = [name for name, _ in stub_ws.calls]
        assert call_names.count("respond_media") == 3
        assert "respond_template_card" in call_names
        assert len(receipts) == 2
        assert isinstance(receipts[1].content[0].data, dict)
        assert receipts[1].content[0].data["echo"] == "echo_rich_1"
    finally:
        await runner.cleanup()

    # 4. 被动回复失败时自动降级为主动推送
    stub_ws.calls.clear()
    stub_ws.fail_respond = True
    fallback_frame = msgspec.json.encode(
        MessageSend(
            bot_id="wxwork",
            bot_self_id=TEST_BOT_ID,
            msg_id="in_msg_1",
            target_type="group",
            target_id=TEST_GROUP_ID,
            content=[Message("text", "降级主动推送测试")],
        )
    )
    await sender.dispatch(fallback_frame)
    assert len(stub_ws.calls) == 1
    assert stub_ws.calls[0][0] == "send_proactive_markdown"
    assert stub_ws.calls[0][1]["chat_type"] == 2
