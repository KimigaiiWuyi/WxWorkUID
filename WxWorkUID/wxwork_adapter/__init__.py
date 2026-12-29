"""企业微信适配器核心桥接与运行时包。"""

from .inbound import InboundContext, callbacks_to_receive, template_card_event_to_receive
from .runtime import BotRunner, BotStatusView, AdapterManager, adapter_runtime, current_runtime
from .outbound import OutboundSender
from .core_bridge import CoreBridge, CoreSocket, resolve_core_ws_url
from .context_store import ReplyContext, MsgDeduplicator, ReplyContextStore, AssistantCallAggregator
from .identity_cache import SeenUserRecord, IdentityDirectory

__all__ = [
    "AdapterManager",
    "AssistantCallAggregator",
    "BotRunner",
    "BotStatusView",
    "CoreBridge",
    "CoreSocket",
    "IdentityDirectory",
    "InboundContext",
    "MsgDeduplicator",
    "OutboundSender",
    "ReplyContext",
    "ReplyContextStore",
    "SeenUserRecord",
    "adapter_runtime",
    "callbacks_to_receive",
    "current_runtime",
    "resolve_core_ws_url",
    "template_card_event_to_receive",
]
