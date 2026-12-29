"""企业微信长连接协议与加解密契约测试。"""

from __future__ import annotations

import io
import json
import base64
import asyncio
import hashlib

import pytest
from PIL import Image
from conftest import TEST_BOT_ID, TEST_SECRET, TEST_USER_ID
from websockets.asyncio.server import ServerConnection, serve
from cryptography.hazmat.primitives.ciphers import Cipher, modes, algorithms

from WxWorkUID.wxwork_protocol.crypto import (
    MediaDecryptError,
    decrypt_media,
    split_utf8_chunks,
    prepare_image_for_upload,
)
from WxWorkUID.wxwork_protocol.models import EventCallbackBody, MessageCallbackBody
from WxWorkUID.wxwork_protocol.ws_client import WeComWsClient


def _encrypt_wecom_media(aeskey: str, plain: bytes) -> bytes:
    key = aeskey.encode("utf-8")
    iv = key[:16]
    pad_len = 32 - (len(plain) % 32)
    padded = plain + bytes([pad_len] * pad_len)
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def test_decrypt_media_32byte_pkcs7_roundtrip_and_rejects_bad_padding() -> None:
    aeskey = "0123456789abcdef0123456789abcdef"
    for payload in (b"hello wecom", b"x" * 16, b"y" * 32, b"\x89PNG\r\n\x1a\n" + b"\x00" * 57):
        encrypted = _encrypt_wecom_media(aeskey, payload)
        assert decrypt_media(aeskey, encrypted) == payload

    tampered = bytearray(_encrypt_wecom_media(aeskey, b"secret"))
    tampered[-1] ^= 0xFF
    with pytest.raises(MediaDecryptError):
        decrypt_media(aeskey, bytes(tampered))

    with pytest.raises(MediaDecryptError):
        decrypt_media("short_key", b"0" * 32)


@pytest.mark.asyncio
async def test_prepare_image_converts_webp_to_png() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(38, 126, 240)).save(buf, format="WEBP")
    prepared = await prepare_image_for_upload(buf.getvalue(), "photo.webp")
    assert prepared.filename == "photo.png"
    assert prepared.data.startswith(b"\x89PNG\r\n\x1a\n")


def test_split_utf8_chunks_respects_byte_limit() -> None:
    line = "早柚企业微信测试行\n"
    text = line * 40
    chunks = split_utf8_chunks(text, max_bytes=120)
    assert len(chunks) > 1
    assert "".join(chunks) == text
    assert all(len(chunk.encode("utf-8")) <= 120 for chunk in chunks)


@pytest.mark.asyncio
async def test_ws_client_subscribe_callback_upload_and_kicked() -> None:
    received_msgs: list[tuple[str, MessageCallbackBody]] = []
    received_events: list[tuple[str, EventCallbackBody]] = []
    kicked_flag = asyncio.Event()
    ready_flag = asyncio.Event()
    server_seen_cmds: list[str] = []
    uploaded_chunks: dict[int, bytes] = {}
    expected_md5: list[str] = []

    async def server_handler(conn: ServerConnection) -> None:
        async for raw in conn:
            frame = json.loads(raw)
            cmd = frame["cmd"]
            req_id = frame["headers"]["req_id"]
            server_seen_cmds.append(cmd)
            if cmd == "aibot_subscribe":
                assert frame["body"] == {"bot_id": TEST_BOT_ID, "secret": TEST_SECRET}
                await conn.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
                # 推送一条用户消息与一条进入会话事件
                await conn.send(
                    json.dumps(
                        {
                            "cmd": "aibot_msg_callback",
                            "headers": {"req_id": "srv_req_msg_1"},
                            "body": {
                                "msgid": "msg_test_001",
                                "aibotid": TEST_BOT_ID,
                                "chattype": "single",
                                "from": {"userid": TEST_USER_ID},
                                "msgtype": "text",
                                "text": {"content": "测试消息"},
                            },
                        }
                    )
                )
                await conn.send(
                    json.dumps(
                        {
                            "cmd": "aibot_event_callback",
                            "headers": {"req_id": "srv_req_evt_1"},
                            "body": {
                                "msgid": "evt_test_001",
                                "create_time": 1700000000,
                                "aibotid": TEST_BOT_ID,
                                "from": {"userid": TEST_USER_ID},
                                "msgtype": "event",
                                "event": {"eventtype": "enter_chat"},
                            },
                        }
                    )
                )
            elif cmd == "aibot_upload_media_init":
                expected_md5.append(frame["body"]["md5"])
                await conn.send(
                    json.dumps(
                        {
                            "headers": {"req_id": req_id},
                            "errcode": 0,
                            "errmsg": "ok",
                            "body": {"upload_id": "up_001"},
                        }
                    )
                )
            elif cmd == "aibot_upload_media_chunk":
                idx = int(frame["body"]["chunk_index"])
                uploaded_chunks[idx] = base64.b64decode(frame["body"]["base64_data"])
                await conn.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
            elif cmd == "aibot_upload_media_finish":
                joined = b"".join(uploaded_chunks[i] for i in sorted(uploaded_chunks))
                assert hashlib.md5(joined).hexdigest() == expected_md5[0]
                await conn.send(
                    json.dumps(
                        {
                            "headers": {"req_id": req_id},
                            "errcode": 0,
                            "errmsg": "ok",
                            "body": {"type": "image", "media_id": "media_ok_123", "created_at": "1700000001"},
                        }
                    )
                )
            elif cmd == "aibot_respond_msg":
                await conn.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
                # 触发顶号事件验证 disconnected_event 处理
                await conn.send(
                    json.dumps(
                        {
                            "cmd": "aibot_event_callback",
                            "headers": {"req_id": "srv_req_kick"},
                            "body": {
                                "msgid": "evt_kick_1",
                                "aibotid": TEST_BOT_ID,
                                "msgtype": "event",
                                "event": {"eventtype": "disconnected_event"},
                            },
                        }
                    )
                )
            else:
                await conn.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))

    async with serve(server_handler, "127.0.0.1", 0) as server:
        sock = next(iter(server.sockets))
        port = sock.getsockname()[1]

        client = WeComWsClient(
            bot_id=TEST_BOT_ID,
            secret=TEST_SECRET,
            ws_url=f"ws://127.0.0.1:{port}",
            heartbeat_interval=30,
        )

        async def on_msg(req_id: str, body: MessageCallbackBody) -> None:
            received_msgs.append((req_id, body))

        async def on_evt(req_id: str, body: EventCallbackBody) -> None:
            received_events.append((req_id, body))

        async def on_kicked() -> None:
            kicked_flag.set()

        client.bind(on_message=on_msg, on_event=on_evt, on_kicked=on_kicked)
        await client.open()

        async def on_ready() -> None:
            ready_flag.set()

        async def on_closed() -> None:
            return None

        serve_task = asyncio.create_task(client.serve_connection(on_ready, on_closed))
        await asyncio.wait_for(ready_flag.wait(), timeout=5.0)

        upload_res = await client.upload_media("image", "sample.png", b"\x89PNG\r\n\x1a\n" + b"a" * 64)
        assert upload_res.media_id == "media_ok_123"

        await client.respond_markdown("srv_req_msg_1", "你好，这是测试回复")
        await asyncio.wait_for(kicked_flag.wait(), timeout=5.0)
        await asyncio.wait_for(serve_task, timeout=5.0)

        assert client.was_kicked is True
        assert len(received_msgs) == 1
        assert received_msgs[0][1].text is not None
        assert received_msgs[0][1].text.content == "测试消息"
        assert len(received_events) == 1
        assert received_events[0][1].event.eventtype == "enter_chat"
        assert "aibot_subscribe" in server_seen_cmds
        assert "aibot_upload_media_finish" in server_seen_cmds
