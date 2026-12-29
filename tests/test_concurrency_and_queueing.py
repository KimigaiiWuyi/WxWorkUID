"""并发执行、同资源 FIFO 排队、非阻塞事件循环与长连接防死锁契约测试。"""

from __future__ import annotations

import os
import sys
import json
import time
import base64
import asyncio
import hashlib
from pathlib import Path
from dataclasses import field, dataclass

import pytest
import msgspec
from conftest import TEST_BOT_ID, TEST_SECRET, TEST_USER_ID
from websockets.asyncio.server import ServerConnection, serve

from gsuid_core.models import Message, MessageSend, MessageReceive
from WxWorkUID.wxwork_cli.client import WeComCliClient
from WxWorkUID.wxwork_cli.services import WeComCliService
from WxWorkUID.wxwork_config.config import BotSettings
from WxWorkUID.wxwork_cli.concurrency import AsyncRWLock, KeyedSerialQueue, ConcurrencyLimiter
from WxWorkUID.wxwork_protocol.models import (
    MediaType,
    WsHeaders,
    JsonObject,
    WsResponse,
    EventCallbackBody,
    MediaUploadResult,
    MessageCallbackBody,
)
from WxWorkUID.wxwork_adapter.outbound import OutboundSender
from WxWorkUID.wxwork_protocol.ws_client import WeComWsClient
from WxWorkUID.wxwork_adapter.context_store import ReplyContextStore


def _create_concurrent_fake_cli(tmp_path: Path) -> tuple[Path, Path]:
    """创建记录时间线、模拟并发延迟、853004 令牌过期与独占文件下载的真实子进程 CLI。"""
    events_dir = tmp_path / "cli_events"
    events_dir.mkdir(parents=True, exist_ok=True)
    py_script = tmp_path / "fake_concurrent_cli.py"
    py_script.write_text(
        f"""
import json, os, sys, time, uuid
from pathlib import Path

cfg_dir = Path(os.environ["WECOM_CLI_CONFIG_DIR"])
cfg_dir.mkdir(parents=True, exist_ok=True)
auth_file = cfg_dir / "authed.json"
expire_marker = cfg_dir / "expire_once.flag"
events_dir = Path({str(events_dir)!r})
args = sys.argv[1:]

def record_event(evt: dict[str, object]) -> None:
    events_dir.mkdir(parents=True, exist_ok=True)
    target = events_dir / f"{{time.monotonic_ns()}}_{{uuid.uuid4().hex[:8]}}.json"
    target.write_text(json.dumps(evt, ensure_ascii=False), encoding="utf-8")

if args == ["auth", "show", "--status"]:
    print("authorized" if auth_file.exists() else "unauthorized")
    sys.exit(0)

if len(args) >= 6 and args[:2] == ["auth", "init"]:
    time.sleep(0.08)
    auth_file.write_text('{{"ok": true}}', encoding="utf-8")
    if expire_marker.exists():
        expire_marker.unlink()
    record_event({{"kind": "auth_init", "ts": time.monotonic()}})
    sys.exit(0)

if args[:2] == ["schema", "list"]:
    (cfg_dir / "cache").mkdir(parents=True, exist_ok=True)
    print("[]")
    sys.exit(0)

payload = {{}}
if "--json" in args:
    payload = json.loads(args[args.index("--json") + 1])

# 模拟 853004 令牌过期：并发请求都观察到过期后，由写锁合并为单次 auth init 再重放。
if expire_marker.exists() and args[:2] == ["todo", "get"]:
    time.sleep(0.05)
    print(json.dumps({{
        "errcode": 853004,
        "errmsg": "token expired",
    }}))
    sys.exit(1)

if args[:2] == ["media", "download"]:
    out_dir = Path(args[args.index("--output-dir") + 1])
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "report.bin"
    time.sleep(0.06)
    # 模拟 wecom-cli Rust create_new(true)：若同目录冲突将抛 FileExistsError。
    with target.open("xb") as fh:
        fh.write(b"wxwork-download-payload")
    print(json.dumps({{"saved_path": str(target)}}))
    sys.exit(0)

delay = float(payload["delay"]) if isinstance(payload, dict) and "delay" in payload else 0.0
tag = str(payload["tag"]) if isinstance(payload, dict) and "tag" in payload else ""
start_ts = time.monotonic()
if delay > 0:
    time.sleep(delay)
end_ts = time.monotonic()
record_event({{"kind": "span", "cmd": " ".join(args[:3]), "tag": tag, "start": start_ts, "end": end_ts}})
print(json.dumps({{"ok": True, "tag": tag}}))
""".strip(),
        encoding="utf-8",
    )

    if sys.platform == "win32":
        wrapper = tmp_path / "fake_concurrent_cli.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return wrapper, events_dir

    wrapper = tmp_path / "fake_concurrent_cli.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
    os.chmod(wrapper, 0o755)
    return wrapper, events_dir


def _read_and_clear_events(events_dir: Path) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for path in sorted(events_dir.glob("*.json")):
        out.append(json.loads(path.read_text(encoding="utf-8")))
        path.unlink()
    return out


def _peak_overlap(intervals: list[tuple[float, float]]) -> int:
    events: list[tuple[float, int]] = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    # 同时间戳先结束再开始，避免边界误判并发重叠。
    events.sort(key=lambda item: (item[0], item[1]))
    cur = 0
    peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


@pytest.mark.asyncio
async def test_async_rwlock_concurrent_readers_fifo_writer_and_cancellation() -> None:
    rw = AsyncRWLock()
    order: list[str] = []
    both_readers_in = asyncio.Event()
    release_readers = asyncio.Event()
    writer_entered = asyncio.Event()
    active_readers = 0
    max_readers = 0

    async def reader(label: str, *, hold: bool) -> None:
        nonlocal active_readers, max_readers
        async with rw.read():
            order.append(f"{label}:enter")
            active_readers += 1
            if active_readers > max_readers:
                max_readers = active_readers
            if hold:
                if active_readers >= 2:
                    both_readers_in.set()
                await release_readers.wait()
            active_readers -= 1
            order.append(f"{label}:exit")

    async def writer(label: str, *, wait_cancel: bool = False) -> None:
        async with rw.write():
            order.append(f"{label}:enter")
            writer_entered.set()
            assert rw.active_readers == 0
            if wait_cancel:
                await asyncio.sleep(10.0)
            await asyncio.sleep(0.03)
            order.append(f"{label}:exit")

    r1 = asyncio.create_task(reader("r1", hold=True))
    r2 = asyncio.create_task(reader("r2", hold=True))
    await asyncio.wait_for(both_readers_in.wait(), timeout=2.0)
    assert max_readers == 2

    # 写者排队后，新读者 r3 必须排在写者之后（FIFO 防写饥饿），且被取消的排队写者不阻塞后续队列。
    w1 = asyncio.create_task(writer("w1"))
    w_cancelled = asyncio.create_task(writer("w_cancel"))
    await asyncio.sleep(0.01)
    r3 = asyncio.create_task(reader("r3", hold=False))
    await asyncio.sleep(0.01)

    w_cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await w_cancelled

    release_readers.set()
    await asyncio.gather(r1, r2, w1, r3)

    assert order.index("w1:enter") > order.index("r1:exit")
    assert order.index("w1:enter") > order.index("r2:exit")
    assert order.index("r3:enter") > order.index("w1:exit")
    assert rw.active_readers == 0
    assert rw.writer_active is False


@pytest.mark.asyncio
async def test_keyed_serial_queue_and_limiter_parallel_across_keys_fifo_within_key() -> None:
    queue = KeyedSerialQueue()
    limiter = ConcurrencyLimiter(2)

    same_key_order: list[str] = []
    cross_key_intervals: list[tuple[float, float]] = []
    in_flight = 0
    peak_in_flight = 0

    async def run_job(key: str | None, label: str, delay: float) -> None:
        nonlocal in_flight, peak_in_flight
        async with queue.hold(key):
            async with limiter.slot():
                in_flight += 1
                if in_flight > peak_in_flight:
                    peak_in_flight = in_flight
                start = time.monotonic()
                if key == "doc:same":
                    same_key_order.append(f"start:{label}")
                await asyncio.sleep(delay)
                end = time.monotonic()
                if key == "doc:same":
                    same_key_order.append(f"end:{label}")
                else:
                    cross_key_intervals.append((start, end))
                in_flight -= 1

    await asyncio.gather(
        run_job("doc:same", "1", 0.04),
        run_job("doc:same", "2", 0.04),
        run_job("doc:same", "3", 0.04),
        run_job("doc:other_a", "a", 0.06),
        run_job("doc:other_b", "b", 0.06),
    )

    assert same_key_order == ["start:1", "end:1", "start:2", "end:2", "start:3", "end:3"]
    assert _peak_overlap(cross_key_intervals) >= 2
    assert peak_in_flight == 2
    assert queue.active_keys == 0
    assert limiter.in_flight == 0
    assert limiter.queued == 0


@pytest.mark.asyncio
async def test_cli_client_real_subprocess_concurrency_same_resource_fifo_auth_coalesce_and_isolated_downloads(
    tmp_path: Path,
) -> None:
    fake_bin, events_dir = _create_concurrent_fake_cli(tmp_path)
    profile_dir = tmp_path / "profile_concurrent"
    client = WeComCliClient(
        bot_id=TEST_BOT_ID,
        secret=TEST_SECRET,
        config_dir=profile_dir,
        binary_path=str(fake_bin),
        max_concurrency=2,
    )
    service = WeComCliService(client)
    await service.ensure_authorized()
    await asyncio.to_thread(_read_and_clear_events, events_dir)

    # 1. 事件循环防阻塞哨兵 + 4 路只读并发受 max_concurrency=2 限制并发与排队
    max_loop_gap = 0.0
    stop_tick = asyncio.Event()

    async def loop_watchdog() -> None:
        nonlocal max_loop_gap
        prev = time.monotonic()
        while not stop_tick.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gap = now - prev
            if gap > max_loop_gap:
                max_loop_gap = gap
            prev = now

    watchdog = asyncio.create_task(loop_watchdog())
    try:
        read_results = await asyncio.gather(*(service.todo_list({"delay": 0.25, "tag": f"read_{i}"}) for i in range(4)))
    finally:
        stop_tick.set()
        await watchdog

    assert all(r.ok for r in read_results)
    # 主事件循环在整个并发子进程期间未出现明显卡顿（容忍 Windows CI 调度抖动）。
    assert max_loop_gap < 0.25

    events = await asyncio.to_thread(_read_and_clear_events, events_dir)
    read_spans = _collect_spans(events, prefix="read_")
    assert _peak_overlap(list(read_spans.values())) == 2

    # 2. 同 docid 写操作严格 FIFO 串行，跨 docid 写操作可并发
    same_doc_tasks = [
        service.doc_contents_append({"docid": "doc_shared", "delay": 0.12, "tag": f"same_{i}"}) for i in range(1, 4)
    ]
    diff_doc_tasks = [
        service.doc_contents_append({"docid": "doc_alpha", "delay": 0.18, "tag": "diff_a"}),
        service.doc_contents_append({"docid": "doc_beta", "delay": 0.18, "tag": "diff_b"}),
    ]
    write_results = await asyncio.gather(*same_doc_tasks)
    assert all(r.ok for r in write_results)
    diff_results = await asyncio.gather(*diff_doc_tasks)
    assert all(r.ok for r in diff_results)

    write_events = await asyncio.to_thread(_read_and_clear_events, events_dir)
    same_spans = _collect_spans(write_events, prefix="same_")
    same_by_start = [tag for tag, _ in sorted(same_spans.items(), key=lambda kv: kv[1][0])]
    same_by_end = [tag for tag, _ in sorted(same_spans.items(), key=lambda kv: kv[1][1])]
    assert same_by_start == ["same_1", "same_2", "same_3"]
    assert same_by_end == ["same_1", "same_2", "same_3"]
    assert _peak_overlap(list(same_spans.values())) == 1
    assert _peak_overlap(list(_collect_spans(write_events, prefix="diff_").values())) == 2

    # 3. 4 路并发触发 853004 令牌过期，必须合并为单次 auth init 后全部重放成功
    (profile_dir / "expire_once.flag").write_text("1", encoding="utf-8")
    replay_results = await asyncio.gather(
        *(service.todo_get({"todo_id": f"t_{i}", "tag": f"replay_{i}"}) for i in range(4))
    )
    assert all(r.ok for r in replay_results)
    replay_events = await asyncio.to_thread(_read_and_clear_events, events_dir)
    auth_inits = [e for e in replay_events if e["kind"] == "auth_init"]
    assert len(auth_inits) == 1

    # 4. 同名并发下载使用隔离下载子目录，不发生 Windows 独占建档冲突
    dl_root = tmp_path / "shared_downloads"
    dl_results = await asyncio.gather(
        *(
            client.call(
                ["media", "download"],
                {"media_id": f"m_{i}"},
                output_dir=dl_root,
                isolate_download_dir=True,
            )
            for i in range(3)
        )
    )
    assert all(r.ok for r in dl_results)
    saved_paths: set[str] = set()
    for res in dl_results:
        assert isinstance(res.data, dict)
        saved_str = str(res.data["saved_path"])
        saved_paths.add(saved_str)
        assert await asyncio.to_thread(Path(saved_str).is_file)
    assert len(saved_paths) == 3


def _collect_spans(events: list[dict[str, object]], *, prefix: str) -> dict[str, tuple[float, float]]:
    spans: dict[str, tuple[float, float]] = {}
    for evt in events:
        if "kind" not in evt or evt["kind"] != "span":
            continue
        tag = str(evt["tag"]) if "tag" in evt else ""
        if not tag.startswith(prefix):
            continue
        start_val = evt["start"]
        end_val = evt["end"]
        if isinstance(start_val, (int, float)) and isinstance(end_val, (int, float)):
            spans[tag] = (float(start_val), float(end_val))
    return spans


@dataclass
class _SlowStubWs:
    delay: float = 0.12
    connected: bool = True
    intervals: dict[str, list[tuple[float, float]]] = field(default_factory=dict)
    delivered: dict[str, list[str]] = field(default_factory=dict)

    async def respond_markdown(
        self,
        req_id: str,
        content: str,
        *,
        feedback_id: str = "",
        to_ai_assistant: JsonObject | None = None,
    ) -> WsResponse:
        return await self.send_proactive_markdown(req_id, 2, content)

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
        return await self.send_proactive_markdown(req_id, 2, content)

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
        return WsResponse(headers=WsHeaders(req_id=req_id))

    async def respond_template_card(self, req_id: str, card: JsonObject) -> WsResponse:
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
        start = time.monotonic()
        await asyncio.sleep(self.delay)
        end = time.monotonic()
        self.intervals.setdefault(chatid, []).append((start, end))
        self.delivered.setdefault(chatid, []).append(content)
        return WsResponse(headers=WsHeaders(req_id=f"req_{chatid}_{len(self.delivered[chatid])}"))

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
        return WsResponse(headers=WsHeaders(req_id="media_req"))

    async def send_proactive_template_card(self, chatid: str, chat_type: int, card: JsonObject) -> WsResponse:
        return WsResponse(headers=WsHeaders(req_id="card_req"))

    async def upload_media(self, media_type: MediaType, filename: str, data: bytes) -> MediaUploadResult:
        return MediaUploadResult(media_type=media_type, media_id="m_1")


@pytest.mark.asyncio
async def test_outbound_sender_nonblocking_call_cross_target_parallel_and_same_target_fifo() -> None:
    ws = _SlowStubWs(delay=0.12)
    settings = BotSettings(
        name="并发测试机器人",
        enable=True,
        bot_id=TEST_BOT_ID,
        secret=TEST_SECRET,
        route_bot_id="WxWorkConc",
        platform_bot_id="wxwork",
        ws_url="wss://openws.work.weixin.qq.com",
        welcome_text="",
        stream_enabled=False,
        enable_cli=False,
        heartbeat_interval=30,
        reconnect_interval=5,
        max_reconnect=0,
        reconnect_on_kicked=False,
        forward_template_card_click=True,
    )

    async def noop_push(msg: MessageReceive) -> None:
        return None

    sender = OutboundSender(
        get_ws=lambda: ws,
        push_core=noop_push,
        contexts=ReplyContextStore(),
        settings=settings,
        max_concurrency=8,
    )

    def _frame(target_id: str, text: str) -> bytes:
        return msgspec.json.encode(
            MessageSend(
                bot_id="wxwork",
                bot_self_id=TEST_BOT_ID,
                target_type="group",
                target_id=target_id,
                content=[Message("text", text)],
            )
        )

    # __call__ 必须立即返回（绝不阻塞核心 _Bot._process 发送协程）。
    t0 = time.monotonic()
    await sender(_frame("chat_a", "a1"))
    await sender(_frame("chat_a", "a2"))
    await sender(_frame("chat_a", "a3"))
    await sender(_frame("chat_b", "b1"))
    enqueue_elapsed = time.monotonic() - t0
    assert enqueue_elapsed < 0.05

    await sender.flush()
    assert ws.delivered["chat_a"] == ["a1", "a2", "a3"]
    assert ws.delivered["chat_b"] == ["b1"]
    assert _peak_overlap(ws.intervals["chat_a"]) == 1
    assert _peak_overlap([ws.intervals["chat_a"][0], ws.intervals["chat_b"][0]]) == 2


@pytest.mark.asyncio
async def test_ws_client_event_callback_sends_reply_without_read_loop_deadlock_and_parallel_chunk_upload() -> None:
    welcome_received = asyncio.Event()
    ready_flag = asyncio.Event()
    in_flight_chunks = 0
    peak_in_flight_chunks = 0
    uploaded_chunks: dict[int, bytes] = {}
    expected_md5 = ""

    async def server_handler(conn: ServerConnection) -> None:
        nonlocal in_flight_chunks, peak_in_flight_chunks, expected_md5
        pending_tasks: set[asyncio.Task[None]] = set()

        async def handle_chunk(req_id: str, idx: int, b64: str) -> None:
            nonlocal in_flight_chunks, peak_in_flight_chunks
            in_flight_chunks += 1
            if in_flight_chunks > peak_in_flight_chunks:
                peak_in_flight_chunks = in_flight_chunks
            await asyncio.sleep(0.1)
            uploaded_chunks[idx] = base64.b64decode(b64)
            in_flight_chunks -= 1
            await conn.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))

        try:
            async for raw in conn:
                frame = json.loads(raw)
                cmd = frame["cmd"]
                req_id = frame["headers"]["req_id"]
                if cmd == "aibot_subscribe":
                    await conn.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
                    await conn.send(
                        json.dumps(
                            {
                                "cmd": "aibot_event_callback",
                                "headers": {"req_id": "srv_enter_1"},
                                "body": {
                                    "msgid": "evt_enter_1",
                                    "aibotid": TEST_BOT_ID,
                                    "from": {"userid": TEST_USER_ID},
                                    "msgtype": "event",
                                    "event": {"eventtype": "enter_chat"},
                                },
                            }
                        )
                    )
                elif cmd == "aibot_respond_welcome_msg":
                    assert req_id == "srv_enter_1"
                    await conn.send(json.dumps({"headers": {"req_id": req_id}, "errcode": 0, "errmsg": "ok"}))
                    welcome_received.set()
                elif cmd == "aibot_upload_media_init":
                    expected_md5 = frame["body"]["md5"]
                    await conn.send(
                        json.dumps(
                            {
                                "headers": {"req_id": req_id},
                                "errcode": 0,
                                "errmsg": "ok",
                                "body": {"upload_id": "up_parallel_1"},
                            }
                        )
                    )
                elif cmd == "aibot_upload_media_chunk":
                    task = asyncio.create_task(
                        handle_chunk(req_id, int(frame["body"]["chunk_index"]), str(frame["body"]["base64_data"]))
                    )
                    pending_tasks.add(task)
                    task.add_done_callback(pending_tasks.discard)
                elif cmd == "aibot_upload_media_finish":
                    joined = b"".join(uploaded_chunks[i] for i in sorted(uploaded_chunks))
                    assert hashlib.md5(joined).hexdigest() == expected_md5
                    await conn.send(
                        json.dumps(
                            {
                                "headers": {"req_id": req_id},
                                "errcode": 0,
                                "errmsg": "ok",
                                "body": {"type": "file", "media_id": "media_parallel_ok", "created_at": "1700000002"},
                            }
                        )
                    )
        finally:
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)

    async with serve(server_handler, "127.0.0.1", 0, max_size=2**26) as server:
        sock = next(iter(server.sockets))
        port = sock.getsockname()[1]

        client = WeComWsClient(
            bot_id=TEST_BOT_ID,
            secret=TEST_SECRET,
            ws_url=f"ws://127.0.0.1:{port}",
            heartbeat_interval=30,
        )

        async def on_msg(req_id: str, body: MessageCallbackBody) -> None:
            return None

        async def on_evt(req_id: str, body: EventCallbackBody) -> None:
            if body.event.eventtype == "enter_chat":
                await client.respond_welcome_text(req_id, "欢迎使用测试助手")

        client.bind(on_message=on_msg, on_event=on_evt)
        await client.open()

        async def on_ready() -> None:
            ready_flag.set()

        async def on_closed() -> None:
            return None

        serve_task = asyncio.create_task(client.serve_connection(on_ready, on_closed))
        await asyncio.wait_for(ready_flag.wait(), timeout=5.0)
        # 若 _read_loop 同步 await on_evt，此处必定死锁超时。
        await asyncio.wait_for(welcome_received.wait(), timeout=3.0)

        # 2.5MB 三分片上传应并发发出多个 chunk。
        blob = b"wxwork_chunk_data_" * (150 * 1024)
        res = await client.upload_media("file", "bundle.bin", blob)
        assert res.media_id == "media_parallel_ok"
        assert peak_in_flight_chunks >= 2

        await client.close()
        await asyncio.wait_for(serve_task, timeout=5.0)
