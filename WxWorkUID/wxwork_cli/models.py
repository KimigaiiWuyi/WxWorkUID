"""wecom-cli 强类型结果、错误、身份与 Schema 模型。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..wxwork_protocol.models import JsonValue, JsonObject

_BOT_NAME_RE = re.compile(r"机器人身份：\s*名字：([^\n\r]+)")
_BOT_ID_RE = re.compile(r"机器人身份：[\s\S]*?ID：([^\s\n\r]+)")
_OWNER_NAME_RE = re.compile(r"授权真人用户身份：\s*名字：([^\n\r]+)")
_OWNER_ID_RE = re.compile(r"授权真人用户身份：[\s\S]*?ID：([^\s\n\r]+)")


@dataclass(frozen=True)
class CliErrorDetail:
    code: int
    error_type: str
    message: str
    instruction: str = ""
    help_message: str = ""
    raw_body: JsonValue = None

    @property
    def is_unauthorized(self) -> bool:
        return self.code == 850002

    def format_user_message(self) -> str:
        """生成面向用户或 AI 的可读报错文案，未授权时原样保留 help_message。"""
        lines: list[str] = []
        if self.help_message:
            lines.append(self.help_message)
        elif self.message:
            lines.append(self.message)
        else:
            lines.append(f"wecom-cli 调用失败（{self.error_type}）")

        if self.instruction and self.instruction not in "\n".join(lines):
            lines.append(f"建议：{self.instruction}")
        return "\n".join(lines)


class WeComCliError(RuntimeError):
    """wecom-cli 执行失败异常。"""

    def __init__(
        self,
        command: tuple[str, ...],
        returncode: int,
        detail: CliErrorDetail,
    ) -> None:
        super().__init__(detail.format_user_message())
        self.command = command
        self.returncode = returncode
        self.detail = detail


@dataclass(frozen=True)
class CliCallResult:
    ok: bool
    command: tuple[str, ...]
    returncode: int
    data: JsonValue
    raw_stdout: str
    stderr: str
    identity_context: str = ""
    security_notice: str = ""
    error: CliErrorDetail | None = None

    def require_ok(self) -> JsonValue:
        if not self.ok:
            detail = self.error or CliErrorDetail(
                code=self.returncode,
                error_type="CliError",
                message=self.stderr or self.raw_stdout or "wecom-cli 执行失败",
            )
            raise WeComCliError(self.command, self.returncode, detail)
        return self.data


@dataclass(frozen=True)
class WeComIdentity:
    bot_name: str
    bot_id: str
    owner_name: str
    owner_userid: str
    raw_context: str

    def public_summary(self) -> str:
        bot_label = self.bot_name or "企业微信机器人"
        owner_label = self.owner_name or "当前授权成员"
        return f"机器人：{bot_label}；授权成员：{owner_label}"


@dataclass(frozen=True)
class SchemaMethod:
    name: str
    description: str


@dataclass(frozen=True)
class SchemaService:
    name: str
    description: str
    skills: tuple[str, ...]
    methods: tuple[SchemaMethod, ...]


@dataclass(frozen=True)
class CapabilityProbeItem:
    key: str
    title: str
    service: str
    status: str
    detail: str
    help_message: str = ""

    def to_dict(self) -> JsonObject:
        return {
            "key": self.key,
            "title": self.title,
            "service": self.service,
            "status": self.status,
            "detail": self.detail,
            "help_message": self.help_message,
        }


def parse_identity_context(raw_context: str) -> WeComIdentity:
    """从 extra_identity_context 文本解析机器人与授权真人身份。"""
    bot_name = _match_group(_BOT_NAME_RE, raw_context)
    bot_id = _match_group(_BOT_ID_RE, raw_context)
    owner_name = _match_group(_OWNER_NAME_RE, raw_context)
    owner_userid = _match_group(_OWNER_ID_RE, raw_context)
    return WeComIdentity(
        bot_name=bot_name,
        bot_id=bot_id,
        owner_name=owner_name,
        owner_userid=owner_userid,
        raw_context=raw_context,
    )


def _match_group(pattern: re.Pattern[str], text: str) -> str:
    matched = pattern.search(text)
    if matched is None:
        return ""
    return matched.group(1).strip()
