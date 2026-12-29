"""企业微信入站消息与事件回调转换为早柚 MessageReceive。"""

from __future__ import annotations

import re
import uuid
import base64
import asyncio
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Callable

from gsuid_core.logger import logger
from gsuid_core.models import Message, MessageReceive

from ..wxwork_config.config import MEDIA_CACHE_DIR
from ..wxwork_protocol.crypto import MediaDecryptError, download_and_decrypt_media
from ..wxwork_protocol.models import (
    QuoteContent,
    EncryptedMedia,
    EventCallbackBody,
    MessageCallbackBody,
)

_GROUP_AT_PREFIX_RE = re.compile(r"^@\S+[\s\u2005]+")
_FILE_INLINE_BASE64_MAX = 8 * 1024 * 1024


@dataclass(frozen=True)
class InboundContext:
    platform_bot_id: str
    bot_self_id: str
    forward_template_card_click: bool
    blacklist: frozenset[str]
    resolve_user_name: Callable[[str], str] | None = None
    resolve_group_name: Callable[[str], str] | None = None


def _strip_group_at_prefix(text: str) -> tuple[str, bool]:
    """剥离企业微信群聊消息开头的 @机器人 名称，保留后续命令前缀。"""
    matched = _GROUP_AT_PREFIX_RE.match(text)
    if matched is None:
        return text, False
    return text[matched.end() :], True


def _encode_base64_ascii(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


async def _decode_image_segment(media: EncryptedMedia) -> Message:
    if not media.url:
        return Message("text", "[图片]")
    try:
        downloaded = await download_and_decrypt_media(media.url, media.aeskey, default_stem="image")
    except MediaDecryptError as exc:
        logger.warning(f"[WxWorkUID] 入站图片解密失败，降级为文本占位: {exc}")
        return Message("text", "[图片]")
    b64 = await asyncio.to_thread(_encode_base64_ascii, downloaded.data)
    return Message("image", f"base64://{b64}")


async def _decode_file_segment(media: EncryptedMedia) -> Message:
    if not media.url:
        return Message("text", "[文件]")
    try:
        downloaded = await download_and_decrypt_media(media.url, media.aeskey, default_stem="file")
    except MediaDecryptError as exc:
        logger.warning(f"[WxWorkUID] 入站文件解密失败，降级为文本占位: {exc}")
        return Message("text", "[文件]")
    if len(downloaded.data) > _FILE_INLINE_BASE64_MAX:
        saved = await _save_media_cache(downloaded.data, downloaded.filename)
        return Message("file", f"{downloaded.filename}|file://{saved}")
    b64 = await asyncio.to_thread(_encode_base64_ascii, downloaded.data)
    return Message("file", f"{downloaded.filename}|{b64}")


async def _decode_video_segment(media: EncryptedMedia) -> Message:
    if not media.url:
        return Message("text", "[视频]")
    try:
        downloaded = await download_and_decrypt_media(media.url, media.aeskey, default_stem="video")
    except MediaDecryptError as exc:
        logger.warning(f"[WxWorkUID] 入站视频解密失败，降级为文本占位: {exc}")
        return Message("text", "[视频]")
    saved = await _save_media_cache(downloaded.data, downloaded.filename)
    return Message("video", f"file://{saved}")


async def _save_media_cache(data: bytes, filename: str) -> Path:
    safe_name = filename.replace("/", "_").replace("\\", "_").strip() or "media.bin"
    target = MEDIA_CACHE_DIR / f"{uuid.uuid4().hex[:12]}_{safe_name}"
    await asyncio.to_thread(target.write_bytes, data)
    return target


async def _quote_to_segments(quote: QuoteContent) -> list[Message]:
    """按早柚协议 §12 拆分引用正文与引用媒体。"""
    text_parts: list[str] = []
    media_segments: list[Message] = []

    if quote.msgtype == "text" and quote.text is not None:
        if quote.text.content.strip():
            text_parts.append(quote.text.content.strip())
    elif quote.msgtype == "voice" and quote.voice is not None:
        if quote.voice.content.strip():
            text_parts.append(quote.voice.content.strip())
    elif quote.msgtype == "image" and quote.image is not None:
        text_parts.append("[图片]")
        media_segments.append(await _decode_image_segment(quote.image))
    elif quote.msgtype == "mixed" and quote.mixed is not None:
        img_medias: list[EncryptedMedia] = []
        for item in quote.mixed.msg_item:
            if item.msgtype == "text" and item.text is not None and item.text.content.strip():
                text_parts.append(item.text.content.strip())
            elif item.msgtype == "image" and item.image is not None:
                text_parts.append("[图片]")
                img_medias.append(item.image)
        if img_medias:
            media_segments.extend(await asyncio.gather(*(_decode_image_segment(m) for m in img_medias)))
    elif quote.msgtype == "file" and quote.file is not None:
        seg = await _decode_file_segment(quote.file)
        text_parts.append("[文件]")
        media_segments.append(seg)
    elif quote.msgtype == "video" and quote.video is not None:
        seg = await _decode_video_segment(quote.video)
        text_parts.append("[视频]")
        media_segments.append(seg)

    segments: list[Message] = []
    joined = "\n".join(text_parts).strip()
    if joined:
        segments.append(Message("reply", joined))
    segments.extend(media_segments)
    return segments


async def _body_to_segments(body: MessageCallbackBody, is_group: bool) -> list[Message]:
    segments: list[Message] = []
    stripped_at = False

    if body.msgtype == "text" and body.text is not None:
        text = body.text.content
        if is_group:
            text, stripped_at = _strip_group_at_prefix(text)
        if text.strip():
            segments.append(Message("text", text.strip()))
    elif body.msgtype == "voice" and body.voice is not None:
        if body.voice.content.strip():
            segments.append(Message("text", body.voice.content.strip()))
    elif body.msgtype == "image" and body.image is not None:
        segments.append(await _decode_image_segment(body.image))
    elif body.msgtype == "mixed" and body.mixed is not None:
        ordered_slots: list[Message | None] = []
        img_tasks: list[tuple[int, EncryptedMedia]] = []
        for item in body.mixed.msg_item:
            if item.msgtype == "text" and item.text is not None:
                text = item.text.content
                if is_group and not stripped_at:
                    text, stripped_at = _strip_group_at_prefix(text)
                if text.strip():
                    ordered_slots.append(Message("text", text.strip()))
            elif item.msgtype == "image" and item.image is not None:
                img_tasks.append((len(ordered_slots), item.image))
                ordered_slots.append(None)
        if img_tasks:
            decoded_imgs = await asyncio.gather(*(_decode_image_segment(media) for _, media in img_tasks))
            for (slot_idx, _), img_seg in zip(img_tasks, decoded_imgs, strict=True):
                ordered_slots[slot_idx] = img_seg
        segments.extend(seg for seg in ordered_slots if seg is not None)
    elif body.msgtype == "file" and body.file is not None:
        segments.append(await _decode_file_segment(body.file))
    elif body.msgtype == "video" and body.video is not None:
        segments.append(await _decode_video_segment(body.video))
    else:
        logger.warning(f"[WxWorkUID] 暂不支持的入站消息类型: {body.msgtype}")

    if body.quote is not None:
        segments.extend(await _quote_to_segments(body.quote))

    return segments


async def callbacks_to_receive(
    items: list[tuple[str, MessageCallbackBody]],
    ctx: InboundContext,
) -> MessageReceive | None:
    """将单条或智能助理聚合后的企业微信消息回调转换为早柚 MessageReceive。"""
    if not items:
        return None
    primary = items[0][1]
    user_id = primary.from_user.userid.strip()
    if not user_id:
        return None
    if user_id in ctx.blacklist:
        logger.debug(f"[WxWorkUID] 用户 {user_id} 在黑名单中，已忽略消息")
        return None

    is_group = primary.chattype == "group" and bool(primary.chatid.strip())
    group_id = primary.chatid.strip() if is_group else None

    content: list[Message] = []
    # 企业微信群聊回调均为 @机器人 触发，补一段 at 使核心置 is_tome=True。
    if is_group:
        content.append(Message("at", ctx.bot_self_id))

    for _, body in items:
        content.extend(await _body_to_segments(body, is_group))

    has_payload = any(seg.type != "at" for seg in content)
    if not has_payload:
        return None

    display_name = ctx.resolve_user_name(user_id) if ctx.resolve_user_name is not None else user_id
    sender: dict[str, object] = {
        "user_id": user_id,
        "nickname": display_name or user_id,
    }
    if is_group and group_id and ctx.resolve_group_name is not None:
        gname = ctx.resolve_group_name(group_id)
        if gname:
            sender["group_name"] = gname
    if primary.compat_info is not None and primary.compat_info.source:
        sender["compat_source"] = primary.compat_info.source

    return MessageReceive(
        bot_id=ctx.platform_bot_id,
        bot_self_id=ctx.bot_self_id,
        msg_id=primary.msgid,
        user_type="group" if is_group else "direct",
        group_id=group_id,
        user_id=user_id,
        sender=sender,
        user_pm=6,
        content=content,
    )


def template_card_event_to_receive(
    body: EventCallbackBody,
    ctx: InboundContext,
) -> MessageReceive | None:
    """将模板卡片按钮点击事件转为入站交互消息。"""
    if not ctx.forward_template_card_click:
        return None
    card_event = body.event.template_card_event
    if card_event is None:
        return None
    user_id = body.from_user.userid.strip()
    if not user_id or user_id in ctx.blacklist:
        return None

    text_parts: list[str] = []
    if card_event.event_key.strip():
        text_parts.append(card_event.event_key.strip())
    if card_event.selected_items is not None:
        for item in card_event.selected_items.selected_item:
            if item.option_ids.option_id:
                joined_opts = ",".join(item.option_ids.option_id)
                text_parts.append(f"{item.question_key}={joined_opts}")

    final_text = " ".join(text_parts).strip()
    if not final_text:
        return None

    is_group = body.chattype == "group" and bool(body.chatid.strip())
    group_id = body.chatid.strip() if is_group else None
    content: list[Message] = []
    if is_group:
        content.append(Message("at", ctx.bot_self_id))
    content.append(Message("text", final_text))

    display_name = ctx.resolve_user_name(user_id) if ctx.resolve_user_name is not None else user_id
    sender: dict[str, object] = {"user_id": user_id, "nickname": display_name or user_id}
    if is_group and group_id and ctx.resolve_group_name is not None:
        gname = ctx.resolve_group_name(group_id)
        if gname:
            sender["group_name"] = gname

    return MessageReceive(
        bot_id=ctx.platform_bot_id,
        bot_self_id=ctx.bot_self_id,
        msg_id=body.msgid,
        user_type="group" if is_group else "direct",
        group_id=group_id,
        user_id=user_id,
        sender=sender,
        user_pm=6,
        content=content,
    )
