"""企业微信智能机器人长连接协议强类型模型。"""

from __future__ import annotations

from typing import Literal, TypeAlias

import msgspec

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]

MediaType: TypeAlias = Literal["file", "image", "voice", "video"]
ReplyStatus: TypeAlias = Literal["waiting", "finished"]


class WsHeaders(msgspec.Struct, kw_only=True):
    req_id: str = ""


class SenderInfo(msgspec.Struct, kw_only=True):
    userid: str = ""


class TextContent(msgspec.Struct, kw_only=True):
    content: str = ""


class EncryptedMedia(msgspec.Struct, kw_only=True):
    url: str = ""
    aeskey: str = ""


class VoiceContent(msgspec.Struct, kw_only=True):
    content: str = ""


class MixedItem(msgspec.Struct, kw_only=True):
    msgtype: str = ""
    text: TextContent | None = None
    image: EncryptedMedia | None = None


class MixedContent(msgspec.Struct, kw_only=True):
    msg_item: list[MixedItem] = msgspec.field(default_factory=list)


class QuoteContent(msgspec.Struct, kw_only=True):
    msgtype: str = ""
    text: TextContent | None = None
    image: EncryptedMedia | None = None
    mixed: MixedContent | None = None
    voice: VoiceContent | None = None
    file: EncryptedMedia | None = None
    video: EncryptedMedia | None = None


class AiAssistantMeta(msgspec.Struct, kw_only=True):
    task_id: str = ""
    sub_id: int = 0
    total_sub_count: int = 0


class CompatInfo(msgspec.Struct, kw_only=True):
    source: str = ""
    from_ai_assistant: AiAssistantMeta | None = None


class MessageCallbackBody(msgspec.Struct, kw_only=True):
    msgid: str = ""
    aibotid: str = ""
    chatid: str = ""
    chattype: str = "single"
    from_user: SenderInfo = msgspec.field(default_factory=SenderInfo, name="from")
    msgtype: str = ""
    text: TextContent | None = None
    image: EncryptedMedia | None = None
    mixed: MixedContent | None = None
    voice: VoiceContent | None = None
    file: EncryptedMedia | None = None
    video: EncryptedMedia | None = None
    quote: QuoteContent | None = None
    compat_info: CompatInfo | None = None


class SelectedOptionIds(msgspec.Struct, kw_only=True):
    option_id: list[str] = msgspec.field(default_factory=list)


class SelectedItem(msgspec.Struct, kw_only=True):
    question_key: str = ""
    option_ids: SelectedOptionIds = msgspec.field(default_factory=SelectedOptionIds)


class SelectedItems(msgspec.Struct, kw_only=True):
    selected_item: list[SelectedItem] = msgspec.field(default_factory=list)


class TemplateCardEventDetail(msgspec.Struct, kw_only=True):
    card_type: str = ""
    event_key: str = ""
    task_id: str = ""
    selected_items: SelectedItems | None = None


class FeedbackEventDetail(msgspec.Struct, kw_only=True):
    id: str = ""
    type: int = 0
    content: str = ""
    inaccurate_reason_list: list[int] = msgspec.field(default_factory=list)


class EventDetail(msgspec.Struct, kw_only=True):
    eventtype: str = ""
    template_card_event: TemplateCardEventDetail | None = None
    feedback_event: FeedbackEventDetail | None = None


class EventCallbackBody(msgspec.Struct, kw_only=True):
    msgid: str = ""
    create_time: int = 0
    aibotid: str = ""
    chatid: str = ""
    chattype: str = "single"
    from_user: SenderInfo = msgspec.field(default_factory=SenderInfo, name="from")
    response_url: str = ""
    msgtype: str = "event"
    event: EventDetail = msgspec.field(default_factory=EventDetail)


class InboundFrame(msgspec.Struct, kw_only=True):
    cmd: str = ""
    headers: WsHeaders = msgspec.field(default_factory=WsHeaders)
    errcode: int | None = None
    errmsg: str = ""
    body: dict[str, object] | None = None


class WsResponse(msgspec.Struct, kw_only=True):
    headers: WsHeaders = msgspec.field(default_factory=WsHeaders)
    errcode: int = 0
    errmsg: str = ""
    body: dict[str, object] | None = None


class MediaUploadResult(msgspec.Struct, kw_only=True):
    media_type: str
    media_id: str
    created_at: str = ""


class WsResponseError(RuntimeError):
    """企业微信长连接请求失败异常。"""

    def __init__(self, cmd: str, errcode: int, errmsg: str, req_id: str = "") -> None:
        detail = f"{errmsg} (errcode={errcode})" if errmsg else f"errcode={errcode}"
        super().__init__(f"企微长连接命令 {cmd} 失败: {detail}")
        self.cmd = cmd
        self.errcode = errcode
        self.errmsg = errmsg
        self.req_id = req_id


def parse_message_body(body: dict[str, object]) -> MessageCallbackBody:
    return msgspec.convert(body, MessageCallbackBody)


def parse_event_body(body: dict[str, object]) -> EventCallbackBody:
    return msgspec.convert(body, EventCallbackBody)


def build_to_ai_assistant(
    reply_status: ReplyStatus,
    task_id: str = "",
) -> JsonObject:
    payload: JsonObject = {"reply_status": reply_status}
    if task_id:
        payload["task_id"] = task_id
    return payload


def to_json_value(raw: object) -> JsonValue:
    """将任意运行时 Python 对象规范化为递归强类型 JsonValue。"""
    if raw is None or isinstance(raw, (str, int, float, bool)):
        return raw
    if isinstance(raw, list):
        return [to_json_value(item) for item in raw]
    if isinstance(raw, dict):
        return {str(k): to_json_value(v) for k, v in raw.items()}
    return str(raw)
