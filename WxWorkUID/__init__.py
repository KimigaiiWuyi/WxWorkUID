"""WxWorkUID 内层插件包入口。"""

from __future__ import annotations

import sys
from types import ModuleType
from pathlib import Path

from gsuid_core.sv import Plugins
from gsuid_core.logger import logger
from gsuid_core.server import on_core_start, on_core_shutdown
from gsuid_core.ai_core.register import ai_skill


def _pin_loader_ancestors() -> None:
    """加载器未建 plugins 父包时补齐命名空间，避免相对导入失败。"""
    parts = __name__.split(".")
    if parts[0] != "plugins":
        return
    for index in range(1, len(parts)):
        qualified = ".".join(parts[:index])
        if qualified in sys.modules:
            continue
        ancestor = ModuleType(qualified)
        ancestor.__package__ = qualified
        ancestor.__path__ = []
        sys.modules[qualified] = ancestor


_pin_loader_ancestors()

Plugins(
    name="WxWorkUID",
    force_prefix=["wxwork"],
    allow_empty_prefix=False,
    alias=["企微", "企业微信"],
)

from . import (  # noqa: E402
    wxwork_web as _wxwork_web,  # noqa: F401
    wxwork_agent as _wxwork_agent,  # noqa: F401
    wxwork_commands as _wxwork_commands,  # noqa: F401
)
from .wxwork_adapter.runtime import adapter_runtime  # noqa: E402

ai_skill(Path(__file__).parent / "skills", plugin="WxWorkUID")


@on_core_start(priority=-1000)
async def _start_wxwork_adapter() -> None:
    await adapter_runtime.start()


@on_core_shutdown(priority=20)
async def _stop_wxwork_adapter() -> None:
    await adapter_runtime.stop()
    logger.info("[WxWorkUID] 插件已退出")
